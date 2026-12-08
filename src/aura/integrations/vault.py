"""Secure local OAuth token vault with opaque handles, hashing, and safe revocation."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import sys
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from aura.integrations.contracts import IntegrationProviderId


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
        if not self.has_active_token(token_id):
            return None
        assert token_id is not None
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
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(raw: bytes) -> bytes | None:
    """Encrypt bytes using Windows DPAPI current-user scope when available."""
    if sys.platform != "win32":
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(raw, len(raw))
        blob_in = _DataBlob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DataBlob()
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            "AURA_OAUTH_TOKEN",
            None,
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(blob_out),
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except Exception:
        return None


def _dpapi_unprotect(cipher: bytes) -> bytes | None:
    """Decrypt bytes previously protected with Windows DPAPI current-user scope."""
    if sys.platform != "win32":
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(cipher, len(cipher))
        blob_in = _DataBlob(len(cipher), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DataBlob()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            0x01,
            ctypes.byref(blob_out),
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except Exception:
        return None


def _xor_stream(data: bytes, key: bytes, nonce: bytes) -> bytes:
    """Deterministic SHA-256 CTR stream cipher fallback when DPAPI is unavailable."""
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


class LocalEncryptedTokenVault:
    """Persistent local token vault using Windows DPAPI (or keyed local fallback)."""

    def __init__(self, vault_dir: Path) -> None:
        self._vault_dir = vault_dir.resolve()
        self._vault_file = self._vault_dir / "tokens.vault.json"
        self._key_file = self._vault_dir / ".vault.key"
        self._records: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def vault_file(self) -> Path:
        return self._vault_file

    def _get_or_create_fallback_key(self) -> bytes:
        self._vault_dir.mkdir(parents=True, exist_ok=True)
        if self._key_file.exists():
            return self._key_file.read_bytes()
        key = os.urandom(32)
        self._key_file.write_bytes(key)
        return key

    def _encrypt_secret(self, plaintext: str) -> dict[str, str]:
        raw = plaintext.encode("utf-8")
        dpapi_blob = _dpapi_protect(raw)
        if dpapi_blob is not None:
            return {
                "scheme": "win32_dpapi",
                "blob": base64.b64encode(dpapi_blob).decode("ascii"),
            }
        key = self._get_or_create_fallback_key()
        nonce = os.urandom(16)
        cipher = _xor_stream(raw, key, nonce)
        mac = hashlib.sha256(key + nonce + cipher).hexdigest()
        return {
            "scheme": "local_keyed_v1",
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "blob": base64.b64encode(cipher).decode("ascii"),
            "mac": mac,
        }

    def _decrypt_secret(self, enc: dict[str, str]) -> str | None:
        scheme = enc.get("scheme")
        blob_b64 = enc.get("blob", "")
        if not blob_b64:
            return None
        blob = base64.b64decode(blob_b64.encode("ascii"))
        if scheme == "win32_dpapi":
            plain = _dpapi_unprotect(blob)
            return plain.decode("utf-8") if plain is not None else None
        if scheme == "local_keyed_v1":
            key = self._get_or_create_fallback_key()
            nonce = base64.b64decode(enc.get("nonce", "").encode("ascii"))
            expected_mac = hashlib.sha256(key + nonce + blob).hexdigest()
            if expected_mac != enc.get("mac"):
                return None
            return _xor_stream(blob, key, nonce).decode("utf-8")
        return None

    def _load(self) -> None:
        if not self._vault_file.exists():
            self._records = {}
            return
        try:
            payload = json.loads(self._vault_file.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                self._records = payload
        except OSError, json.JSONDecodeError:
            self._records = {}

    def _persist(self) -> None:
        self._vault_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._vault_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._records, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self._vault_file)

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
            "encrypted_secret": self._encrypt_secret(access_token),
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
        if not self.has_active_token(token_id):
            return None
        assert token_id is not None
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
