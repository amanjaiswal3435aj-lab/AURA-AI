"""Secure local OAuth token vault with opaque handles, hashing, and safe revocation."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import logging
import os
import shutil
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from aura.core.exceptions import AuraError
from aura.integrations.contracts import IntegrationProviderId

logger = logging.getLogger(__name__)


class TokenVaultError(AuraError):
    """Raised when secure token protection or persistence fails closed."""


@runtime_checkable
class TokenVaultProtocol(Protocol):
    """Protocol for opaque OAuth token storage without leaking secrets."""

    def store_token(
        self,
        provider_id: IntegrationProviderId,
        access_token: str,
        scopes: tuple[str, ...],
    ) -> str:
        """Store an access token and return an opaque token_id."""

    def has_active_token(self, token_id: str | None) -> bool:
        """Return True if token_id exists and has not been revoked."""

    def get_access_token(self, token_id: str | None) -> str | None:
        """Retrieve an active access token for internal official API calls only."""

    def revoke_token(self, token_id: str | None) -> bool:
        """Revoke and purge token material for token_id."""

    def list_active_token_ids(self) -> tuple[str, ...]:
        """Return active opaque token IDs (never raw token values)."""


class InMemoryTokenVault:
    """In-memory vault storing opaque token references, SHA-256 digests, and revocation state."""

    def __init__(self) -> None:
        self._records: dict[str, dict[str, Any]] = {}
        self._secrets: dict[str, str] = {}

    def store_token(
        self,
        provider_id: IntegrationProviderId,
        access_token: str,
        scopes: tuple[str, ...],
    ) -> str:
        token_id = f"tok-{provider_id.value}-{uuid.uuid4().hex[:12]}"
        digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        self._records[token_id] = {
            "provider_id": provider_id.value,
            "digest": digest,
            "scopes": list(scopes),
            "revoked": False,
        }
        self._secrets[token_id] = access_token
        return token_id

    def has_active_token(self, token_id: str | None) -> bool:
        if not token_id:
            return False
        rec = self._records.get(token_id)
        return rec is not None and not rec.get("revoked", True) and token_id in self._secrets

    def get_access_token(self, token_id: str | None) -> str | None:
        if not token_id or not self.has_active_token(token_id):
            return None
        return self._secrets.get(token_id)

    def revoke_token(self, token_id: str | None) -> bool:
        if not token_id or token_id not in self._records:
            return False
        self._records[token_id]["revoked"] = True
        self._secrets.pop(token_id, None)
        return True

    def list_active_token_ids(self) -> tuple[str, ...]:
        return tuple(tid for tid in self._records if self.has_active_token(tid))


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.c_void_p),
    ]


_WIN32_DPAPI_FUNCS: tuple[Any, Any, Any] | None = None


def _get_win32_dpapi_funcs() -> tuple[Any, Any, Any]:
    """Load and type-annotate Win32 DPAPI and LocalFree functions for 64-bit safety."""
    global _WIN32_DPAPI_FUNCS
    if _WIN32_DPAPI_FUNCS is not None:
        return _WIN32_DPAPI_FUNCS

    from ctypes import wintypes

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    protect = crypt32.CryptProtectData
    protect.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    protect.restype = wintypes.BOOL

    unprotect = crypt32.CryptUnprotectData
    unprotect.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    unprotect.restype = wintypes.BOOL

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    _WIN32_DPAPI_FUNCS = (protect, unprotect, local_free)
    return _WIN32_DPAPI_FUNCS


def _dpapi_protect(raw: bytes) -> bytes | None:
    """Encrypt bytes using Windows DPAPI current-user scope when available."""
    if sys.platform != "win32":
        return None
    try:
        protect, _unprotect, local_free = _get_win32_dpapi_funcs()
        buf = ctypes.create_string_buffer(raw, max(len(raw), 1))
        blob_in = _DataBlob(len(raw), ctypes.addressof(buf))
        blob_out = _DataBlob()
        ok = protect(
            ctypes.byref(blob_in),
            "AURA_OAUTH_TOKEN",
            None,
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(blob_out),
        )
        if not ok:
            err = ctypes.get_last_error()
            logger.warning("Win32 DPAPI CryptProtectData failed (winerror=%s).", err)
            return None
        try:
            if not blob_out.pbData:
                return b""
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            if blob_out.pbData:
                local_free(blob_out.pbData)
    except Exception as exc:
        logger.warning("Win32 DPAPI protect raised %s: %s", type(exc).__name__, exc)
        return None


def _dpapi_unprotect(cipher: bytes) -> bytes | None:
    """Decrypt bytes previously protected with Windows DPAPI current-user scope."""
    if sys.platform != "win32":
        return None
    try:
        _protect, unprotect, local_free = _get_win32_dpapi_funcs()
        buf = ctypes.create_string_buffer(cipher, max(len(cipher), 1))
        blob_in = _DataBlob(len(cipher), ctypes.addressof(buf))
        blob_out = _DataBlob()
        ok = unprotect(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(blob_out),
        )
        if not ok:
            err = ctypes.get_last_error()
            logger.warning("Win32 DPAPI CryptUnprotectData failed (winerror=%s).", err)
            return None
        try:
            if not blob_out.pbData:
                return b""
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            if blob_out.pbData:
                local_free(blob_out.pbData)
    except Exception as exc:
        logger.warning("Win32 DPAPI unprotect raised %s: %s", type(exc).__name__, exc)
        return None


def _xor_stream(data: bytes, key: bytes, nonce: bytes) -> bytes:
    """Legacy SHA-256 CTR stream helper retained strictly for decrypting v1 vault blobs."""
    out = bytearray(len(data))
    counter = 0
    pos = 0
    while pos < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        chunk = data[pos : pos + len(block)]
        for i, b in enumerate(chunk):
            out[pos + i] = b ^ block[i]
        pos += len(chunk)
        counter += 1
    return bytes(out)


def _derive_fallback_subkeys(master_key: bytes) -> tuple[bytes, bytes]:
    """Derive domain-separated encryption and MAC subkeys via HMAC-SHA256."""
    enc_key = hmac.new(master_key, b"aura.vault.enc.v2", hashlib.sha256).digest()
    mac_key = hmac.new(master_key, b"aura.vault.mac.v2", hashlib.sha256).digest()
    return enc_key, mac_key


def _hmac_ctr_stream(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    """HMAC-SHA256 CTR stream cipher for non-Windows local fallback encryption."""
    out = bytearray(len(data))
    counter = 0
    pos = 0
    while pos < len(data):
        block = hmac.new(
            enc_key,
            nonce + counter.to_bytes(8, "big"),
            hashlib.sha256,
        ).digest()
        chunk = data[pos : pos + len(block)]
        for i, b in enumerate(chunk):
            out[pos + i] = b ^ block[i]
        pos += len(chunk)
        counter += 1
    return bytes(out)


def _compute_v2_mac(mac_key: bytes, nonce: bytes, cipher: bytes) -> str:
    """Compute Encrypt-then-MAC HMAC-SHA256 authentication tag over v2 header, nonce, and body."""
    return hmac.new(
        mac_key,
        b"local_hmac_v2|" + nonce + cipher,
        hashlib.sha256,
    ).hexdigest()


class LocalEncryptedTokenVault:
    """Persistent local token vault using Windows DPAPI (fail-closed on Windows)."""

    def __init__(
        self,
        vault_dir: Path,
        *,
        allow_insecure_fallback: bool = False,
    ) -> None:
        self._vault_dir = vault_dir.resolve()
        self._vault_file = self._vault_dir / "tokens.vault.json"
        self._key_file = self._vault_dir / ".vault.key"
        self._allow_insecure_fallback = allow_insecure_fallback
        self._corrupt_backup_path: Path | None = None
        self._records: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def vault_file(self) -> Path:
        return self._vault_file

    @property
    def corrupt_backup_path(self) -> Path | None:
        """Return the quarantined backup path if a corrupted vault file was detected on load."""
        return self._corrupt_backup_path

    def _get_or_create_fallback_key(self) -> bytes:
        self._vault_dir.mkdir(parents=True, exist_ok=True)
        if self._key_file.exists():
            return self._key_file.read_bytes()
        key = os.urandom(32)
        self._key_file.write_bytes(key)
        if sys.platform != "win32":
            try:
                os.chmod(self._key_file, 0o600)
            except OSError as exc:
                logger.warning("Could not restrict vault key file permissions: %s", exc)
        return key

    def _encrypt_secret(self, plaintext: str) -> dict[str, str]:
        raw = plaintext.encode("utf-8")
        if sys.platform == "win32":
            dpapi_blob = _dpapi_protect(raw)
            if dpapi_blob is not None:
                return {
                    "scheme": "win32_dpapi",
                    "blob": base64.b64encode(dpapi_blob).decode("ascii"),
                }
            if not self._allow_insecure_fallback:
                raise TokenVaultError(
                    "Windows DPAPI encryption failed; refusing to downgrade token protection "
                    "to an adjacent local key file."
                )

        master_key = self._get_or_create_fallback_key()
        enc_key, mac_key = _derive_fallback_subkeys(master_key)
        nonce = os.urandom(16)
        cipher = _hmac_ctr_stream(raw, enc_key, nonce)
        mac = _compute_v2_mac(mac_key, nonce, cipher)
        return {
            "scheme": "local_hmac_v2",
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "blob": base64.b64encode(cipher).decode("ascii"),
            "mac": mac,
        }

    def _decrypt_secret(self, enc: dict[str, str]) -> str | None:
        scheme = enc.get("scheme")
        blob_b64 = enc.get("blob", "")
        if not isinstance(blob_b64, str) or not blob_b64:
            return None
        try:
            blob = base64.b64decode(blob_b64.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError) as exc:
            logger.warning("Failed to base64-decode vault blob: %s", exc)
            return None

        if scheme == "win32_dpapi":
            plain = _dpapi_unprotect(blob)
            if plain is None:
                return None
            try:
                return plain.decode("utf-8")
            except UnicodeDecodeError as exc:
                logger.warning("DPAPI-decrypted vault secret was not valid UTF-8: %s", exc)
                return None

        if scheme == "local_hmac_v2":
            nonce_b64 = enc.get("nonce", "")
            provided_mac = enc.get("mac", "")
            if not isinstance(nonce_b64, str) or not isinstance(provided_mac, str):
                return None
            if not self._key_file.exists():
                return None
            try:
                nonce = base64.b64decode(nonce_b64.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError) as exc:
                logger.warning("Failed to decode v2 vault nonce: %s", exc)
                return None
            master_key = self._key_file.read_bytes()
            enc_key, mac_key = _derive_fallback_subkeys(master_key)
            expected_mac = _compute_v2_mac(mac_key, nonce, blob)
            if not hmac.compare_digest(expected_mac, provided_mac):
                logger.warning("Vault v2 MAC verification failed (possible tampering).")
                return None
            try:
                return _hmac_ctr_stream(blob, enc_key, nonce).decode("utf-8")
            except UnicodeDecodeError as exc:
                logger.warning("Decrypted v2 vault secret was not valid UTF-8: %s", exc)
                return None

        if scheme == "local_keyed_v1":
            nonce_b64 = enc.get("nonce", "")
            provided_mac = enc.get("mac", "")
            if not isinstance(nonce_b64, str) or not isinstance(provided_mac, str):
                return None
            if not self._key_file.exists():
                return None
            try:
                nonce = base64.b64decode(nonce_b64.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError) as exc:
                logger.warning("Failed to decode legacy v1 vault nonce: %s", exc)
                return None
            key = self._key_file.read_bytes()
            expected_mac = hashlib.sha256(key + nonce + blob).hexdigest()
            if not hmac.compare_digest(expected_mac, provided_mac):
                logger.warning("Legacy v1 vault MAC verification failed (possible tampering).")
                return None
            try:
                return _xor_stream(blob, key, nonce).decode("utf-8")
            except UnicodeDecodeError as exc:
                logger.warning("Decrypted legacy v1 vault secret was not valid UTF-8: %s", exc)
                return None

        return None

    def _quarantine_corrupt_vault(self, reason: str) -> None:
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        backup = self._vault_file.with_name(
            f"{self._vault_file.name}.corrupt.{stamp}.{uuid.uuid4().hex[:6]}"
        )
        try:
            shutil.copy2(self._vault_file, backup)
            self._corrupt_backup_path = backup
            logger.warning(
                "Vault file '%s' was corrupted (%s); quarantined copy to '%s'.",
                self._vault_file,
                reason,
                backup,
            )
        except OSError as exc:
            logger.error(
                "Vault file '%s' was corrupted (%s) and could not be quarantined: %s",
                self._vault_file,
                reason,
                exc,
            )

    def _load(self) -> None:
        if not self._vault_file.exists():
            self._records = {}
            return
        try:
            payload = json.loads(self._vault_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            self._quarantine_corrupt_vault(f"invalid JSON: {exc}")
            self._records = {}
            return
        except OSError as exc:
            logger.warning("Failed to read vault file '%s': %s", self._vault_file, exc)
            self._records = {}
            return

        if isinstance(payload, dict):
            self._records = payload
        else:
            self._quarantine_corrupt_vault("top-level JSON payload is not an object")
            self._records = {}

    def _persist(self) -> None:
        self._vault_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._vault_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._records, indent=2, sort_keys=True), encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(tmp, 0o600)
            except OSError as exc:
                logger.warning("Could not restrict vault temp file permissions: %s", exc)
        tmp.replace(self._vault_file)

    def store_token(
        self,
        provider_id: IntegrationProviderId,
        access_token: str,
        scopes: tuple[str, ...],
    ) -> str:
        token_id = f"tok-{provider_id.value}-{uuid.uuid4().hex[:12]}"
        digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        encrypted_secret = self._encrypt_secret(access_token)
        self._records[token_id] = {
            "provider_id": provider_id.value,
            "digest": digest,
            "scopes": list(scopes),
            "revoked": False,
            "encrypted_secret": encrypted_secret,
        }
        self._persist()
        return token_id

    def has_active_token(self, token_id: str | None) -> bool:
        if not token_id:
            return False
        rec = self._records.get(token_id)
        return (
            rec is not None
            and not rec.get("revoked", True)
            and isinstance(rec.get("encrypted_secret"), dict)
        )

    def get_access_token(self, token_id: str | None) -> str | None:
        if not token_id or not self.has_active_token(token_id):
            return None
        enc = self._records[token_id].get("encrypted_secret")
        if not isinstance(enc, dict):
            return None
        return self._decrypt_secret(enc)

    def revoke_token(self, token_id: str | None) -> bool:
        if not token_id or token_id not in self._records:
            return False
        self._records[token_id]["revoked"] = True
        self._records[token_id].pop("encrypted_secret", None)
        self._persist()
        return True

    def list_active_token_ids(self) -> tuple[str, ...]:
        return tuple(tid for tid in self._records if self.has_active_token(tid))
