"""Stage 1A (SEC-002) security regression tests for LocalEncryptedTokenVault."""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest

from aura.integrations import (
    IntegrationProviderId,
    LocalEncryptedTokenVault,
    TokenVaultError,
)
from aura.integrations import vault as vault_mod


def test_sec002_vault_contains_no_runtime_assert_statements() -> None:
    src = Path(vault_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    asserts = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    assert asserts == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI test requires win32.")
def test_sec002_win32_dpapi_ffi_typed_and_roundtrips_without_key_file(tmp_path: Path) -> None:
    protect, unprotect, local_free = vault_mod._get_win32_dpapi_funcs()
    assert protect.argtypes is not None and len(protect.argtypes) == 7
    assert protect.restype is not None
    assert unprotect.argtypes is not None and len(unprotect.argtypes) == 7
    assert unprotect.restype is not None
    assert local_free.argtypes is not None and len(local_free.argtypes) == 1
    assert local_free.restype is not None

    vdir = tmp_path / "dpapi_vault"
    vault = LocalEncryptedTokenVault(vdir)
    secret = "oauth-dpapi-secret-token-check-987654"
    tid = vault.store_token(IntegrationProviderId.GMAIL, secret, ("gmail.readonly",))

    assert not (vdir / ".vault.key").exists()
    raw_json = json.loads(vault.vault_file.read_text(encoding="utf-8"))
    assert raw_json[tid]["encrypted_secret"]["scheme"] == "win32_dpapi"
    assert secret not in vault.vault_file.read_text(encoding="utf-8")

    reloaded = LocalEncryptedTokenVault(vdir)
    assert reloaded.get_access_token(tid) == secret

    raw_json[tid]["encrypted_secret"]["blob"] = base64.b64encode(b"tampered-dpapi").decode("ascii")
    vault.vault_file.write_text(json.dumps(raw_json), encoding="utf-8")
    tampered = LocalEncryptedTokenVault(vdir)
    assert tampered.get_access_token(tid) is None


def test_sec002_windows_fails_closed_when_dpapi_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vdir = tmp_path / "fail_closed_vault"
    monkeypatch.setattr(vault_mod.sys, "platform", "win32")
    monkeypatch.setattr(vault_mod, "_dpapi_protect", lambda _raw: None)

    vault = LocalEncryptedTokenVault(vdir)
    with pytest.raises(TokenVaultError, match="DPAPI"):
        vault.store_token(IntegrationProviderId.GITHUB, "gho_secret_token", ("repo",))

    assert not (vdir / ".vault.key").exists()
    assert not vault.vault_file.exists()


def test_sec002_hmac_v2_fallback_authenticates_and_rejects_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vdir = tmp_path / "hmac_v2_vault"
    monkeypatch.setattr(vault_mod, "_dpapi_protect", lambda _raw: None)

    vault = LocalEncryptedTokenVault(vdir, allow_insecure_fallback=True)
    secret = "oauth-v2-fallback-secret-12345"
    tid = vault.store_token(IntegrationProviderId.GOOGLE_DRIVE, secret, ("drive.readonly",))

    data = json.loads(vault.vault_file.read_text(encoding="utf-8"))
    enc = data[tid]["encrypted_secret"]
    assert enc["scheme"] == "local_hmac_v2"
    assert secret not in vault.vault_file.read_text(encoding="utf-8")
    reloaded = LocalEncryptedTokenVault(vdir, allow_insecure_fallback=True)
    assert reloaded.get_access_token(tid) == secret

    cipher_bytes = bytearray(base64.b64decode(enc["blob"]))
    cipher_bytes[0] ^= 0xFF
    data[tid]["encrypted_secret"]["blob"] = base64.b64encode(bytes(cipher_bytes)).decode("ascii")
    vault.vault_file.write_text(json.dumps(data), encoding="utf-8")
    tampered = LocalEncryptedTokenVault(vdir, allow_insecure_fallback=True)
    assert tampered.get_access_token(tid) is None

    data[tid]["encrypted_secret"]["blob"] = "!!!not-valid-base64!!!"
    vault.vault_file.write_text(json.dumps(data), encoding="utf-8")
    bad_b64 = LocalEncryptedTokenVault(vdir, allow_insecure_fallback=True)
    assert bad_b64.get_access_token(tid) is None


def test_sec002_legacy_v1_decrypts_and_rejects_bad_mac(tmp_path: Path) -> None:
    vdir = tmp_path / "legacy_v1_vault"
    vdir.mkdir()
    key = b"0123456789abcdef0123456789abcdef"
    nonce = b"1234567890abcdef"
    secret = "legacy-oauth-token-v1"
    cipher = vault_mod._xor_stream(secret.encode("utf-8"), key, nonce)
    mac = hashlib.sha256(key + nonce + cipher).hexdigest()

    (vdir / ".vault.key").write_bytes(key)
    payload = {
        "tok-gmail-legacy001": {
            "provider_id": "gmail",
            "digest": hashlib.sha256(secret.encode("utf-8")).hexdigest(),
            "scopes": ["gmail.readonly"],
            "revoked": False,
            "encrypted_secret": {
                "scheme": "local_keyed_v1",
                "nonce": base64.b64encode(nonce).decode("ascii"),
                "blob": base64.b64encode(cipher).decode("ascii"),
                "mac": mac,
            },
        }
    }
    (vdir / "tokens.vault.json").write_text(json.dumps(payload), encoding="utf-8")

    vault = LocalEncryptedTokenVault(vdir)
    assert vault.get_access_token("tok-gmail-legacy001") == secret

    payload["tok-gmail-legacy001"]["encrypted_secret"]["mac"] = "0" * 64
    (vdir / "tokens.vault.json").write_text(json.dumps(payload), encoding="utf-8")
    assert LocalEncryptedTokenVault(vdir).get_access_token("tok-gmail-legacy001") is None


def test_sec002_corrupt_vault_is_quarantined_and_never_silently_lost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vdir = tmp_path / "corrupt_vault"
    vdir.mkdir()
    corrupt_bytes = "{corrupted-json-payload"
    vault_file = vdir / "tokens.vault.json"
    vault_file.write_text(corrupt_bytes, encoding="utf-8")

    vault = LocalEncryptedTokenVault(vdir, allow_insecure_fallback=True)
    backup = vault.corrupt_backup_path
    assert backup is not None
    assert backup.exists()
    assert backup.read_text(encoding="utf-8") == corrupt_bytes

    monkeypatch.setattr(vault_mod, "_dpapi_protect", lambda _raw: None)
    tid = vault.store_token(IntegrationProviderId.GITHUB, "new-token-after-recovery", ("repo",))
    assert vault.get_access_token(tid) == "new-token-after-recovery"
    assert backup.read_text(encoding="utf-8") == corrupt_bytes

    vdir2 = tmp_path / "corrupt_list_vault"
    vdir2.mkdir()
    (vdir2 / "tokens.vault.json").write_text("[1, 2, 3]", encoding="utf-8")
    vault2 = LocalEncryptedTokenVault(vdir2)
    assert vault2.corrupt_backup_path is not None
    assert vault2.corrupt_backup_path.read_text(encoding="utf-8") == "[1, 2, 3]"
