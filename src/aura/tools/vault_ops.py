"""Password-protected AES-256-GCM local file vault tools (Item 20)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import struct
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import Field

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import (
    assert_not_reparse_point,
    is_reparse_point_or_symlink,
    resolve_approved_path,
    validate_path_component,
)

_VAULT_MAGIC = b"AURAVLT1"
_SALT_LEN = 16
_NONCE_LEN = 12
_PBKDF2_ITERATIONS = 600_000
_MAX_VAULT_FILE_BYTES = 100 * 1024 * 1024  # 100 MB cap


def _derive_key(passphrase: str, salt: bytes, iterations: int = _PBKDF2_ITERATIONS) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        salt,
        iterations,
        dklen=32,
    )


def encrypt_bytes_to_vault_blob(
    plaintext: bytes,
    *,
    passphrase: str,
    original_name: str,
    iterations: int = _PBKDF2_ITERATIONS,
) -> bytes:
    """Encrypt bytes into an authenticated AURAVLT1 AES-256-GCM binary container."""
    salt = os.urandom(_SALT_LEN)
    nonce = os.urandom(_NONCE_LEN)
    key = _derive_key(passphrase, salt, iterations=iterations)
    header_meta = {
        "original_name": original_name,
        "original_size": len(plaintext),
        "locked_at_utc": datetime.now(UTC).isoformat(),
        "kdf": "pbkdf2_sha256",
        "iterations": iterations,
    }
    header_bytes = json.dumps(header_meta, separators=(",", ":")).encode("utf-8")
    prefix = _VAULT_MAGIC + struct.pack(">I", len(header_bytes)) + header_bytes + salt + nonce
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, associated_data=prefix)
    return prefix + ciphertext


def read_vault_header(blob: bytes) -> dict[str, object]:
    """Parse unencrypted container metadata header without decrypting payload."""
    if len(blob) < len(_VAULT_MAGIC) + 4 or not blob.startswith(_VAULT_MAGIC):
        raise ToolExecutionError("File is not a valid AURA encrypted vault container.")
    header_len = struct.unpack(">I", blob[len(_VAULT_MAGIC) : len(_VAULT_MAGIC) + 4])[0]
    header_start = len(_VAULT_MAGIC) + 4
    header_end = header_start + header_len
    if header_len == 0 or header_end + _SALT_LEN + _NONCE_LEN >= len(blob):
        raise ToolExecutionError("Corrupted AURA vault container header.")
    try:
        meta = json.loads(blob[header_start:header_end].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolExecutionError("Invalid JSON metadata in AURA vault container.") from exc
    if not isinstance(meta, dict):
        raise ToolExecutionError("Unexpected metadata structure in AURA vault container.")
    return meta


def decrypt_vault_blob(blob: bytes, *, passphrase: str) -> tuple[bytes, dict[str, object]]:
    """Authenticate and decrypt an AURAVLT1 container, failing closed on wrong passphrase."""
    meta = read_vault_header(blob)
    header_len = struct.unpack(">I", blob[len(_VAULT_MAGIC) : len(_VAULT_MAGIC) + 4])[0]
    header_end = len(_VAULT_MAGIC) + 4 + header_len
    salt_end = header_end + _SALT_LEN
    nonce_end = salt_end + _NONCE_LEN

    salt = blob[header_end:salt_end]
    nonce = blob[salt_end:nonce_end]
    prefix = blob[:nonce_end]
    ciphertext = blob[nonce_end:]
    iterations = int(meta.get("iterations", _PBKDF2_ITERATIONS))
    if iterations < 100_000 or iterations > 2_000_000:
        raise ToolExecutionError("Unsupported PBKDF2 iteration count in vault file.")

    key = _derive_key(passphrase, salt, iterations=iterations)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, associated_data=prefix)
    except InvalidTag as exc:
        raise ToolExecutionError(
            "Decryption failed: incorrect passphrase or tampered vault file."
        ) from exc
    return plaintext, meta


def _secure_remove_file(path: Path) -> None:
    size = path.stat().st_size
    if size > 0:
        with path.open("r+b") as fh:
            remaining = size
            zero_chunk = b"\x00" * 65536
            while remaining > 0:
                step = min(len(zero_chunk), remaining)
                fh.write(zero_chunk[:step])
                remaining -= step
            fh.flush()
            os.fsync(fh.fileno())
    path.unlink()


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class VaultListFilesInput(StrictToolModel):
    """List encrypted files stored inside the local AURA vault."""


class VaultItemSummary(StrictToolModel):
    vault_filename: str
    original_name: str
    original_size_bytes: int = Field(ge=0)
    encrypted_size_bytes: int = Field(ge=0)
    locked_at_utc: str


class VaultListFilesOutput(StrictToolModel):
    vault_directory: str
    count: int = Field(ge=0)
    items: tuple[VaultItemSummary, ...] = ()


class VaultLockFileInput(StrictToolModel):
    """Encrypt an approved file with AES-256-GCM into the locked local vault."""

    source_path: str = Field(min_length=1, max_length=600)
    passphrase: str = Field(
        min_length=8,
        max_length=256,
        description="Passphrase (at least 8 characters) used to encrypt the file.",
    )
    vault_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        description="Optional filename inside the vault (auto-appends .auravault).",
    )
    output_path: str | None = Field(
        default=None,
        min_length=1,
        max_length=600,
        description="Optional custom approved output path instead of the default vault folder.",
    )
    remove_original: bool = False
    overwrite: bool = False


class VaultLockFileOutput(StrictToolModel):
    source_path: str
    vault_file_path: str
    vault_filename: str
    encrypted_bytes: int = Field(ge=1)
    original_removed: bool


class VaultUnlockFileInput(StrictToolModel):
    """Decrypt a password-protected .auravault file back into an approved output path."""

    vault_filename: str | None = Field(
        default=None,
        min_length=1,
        max_length=180,
        description="Filename inside the local AURA vault (from vault_list_files).",
    )
    source_path: str | None = Field(
        default=None,
        min_length=1,
        max_length=600,
        description="Optional full approved path to a standalone .auravault file.",
    )
    passphrase: str = Field(min_length=8, max_length=256)
    output_path: str = Field(min_length=1, max_length=600)
    overwrite: bool = False


class VaultUnlockFileOutput(StrictToolModel):
    vault_source: str
    output_path: str
    original_name: str
    bytes_written: int = Field(ge=0)


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class VaultListFilesTool(BaseTool[VaultListFilesInput, VaultListFilesOutput]):
    def __init__(self, vault_directory: Path) -> None:
        self._vault_dir = vault_directory
        self._metadata = ToolMetadata(
            name="vault_list_files",
            description=(
                "List password-protected encrypted files stored in the locked local AURA vault."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[VaultListFilesInput]:
        return VaultListFilesInput

    @property
    def output_model(self) -> type[VaultListFilesOutput]:
        return VaultListFilesOutput

    def _run_sync(self) -> VaultListFilesOutput:
        if not self._vault_dir.exists():
            return VaultListFilesOutput(vault_directory=str(self._vault_dir), count=0, items=())
        items: list[VaultItemSummary] = []
        for entry in sorted(self._vault_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file() or entry.suffix.lower() != ".auravault":
                continue
            if is_reparse_point_or_symlink(entry, fail_closed=True):
                continue
            try:
                blob = entry.read_bytes()
                meta = read_vault_header(blob)
            except OSError, ToolExecutionError:
                continue
            items.append(
                VaultItemSummary(
                    vault_filename=entry.name,
                    original_name=str(meta.get("original_name", entry.stem)),
                    original_size_bytes=int(meta.get("original_size", 0)),
                    encrypted_size_bytes=len(blob),
                    locked_at_utc=str(meta.get("locked_at_utc", "")),
                )
            )
        return VaultListFilesOutput(
            vault_directory=str(self._vault_dir),
            count=len(items),
            items=tuple(items),
        )

    async def execute(self, params: VaultListFilesInput) -> VaultListFilesOutput:
        _ = params
        return await asyncio.to_thread(self._run_sync)


class VaultLockFileTool(BaseTool[VaultLockFileInput, VaultLockFileOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        vault_directory: Path,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._vault_dir = vault_directory
        self._metadata = ToolMetadata(
            name="vault_lock_file",
            description=(
                "Encrypt and password-protect an approved sensitive file with AES-256-GCM "
                "into the locked local AURA vault (optionally removing the plaintext original)."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[VaultLockFileInput]:
        return VaultLockFileInput

    @property
    def output_model(self) -> type[VaultLockFileOutput]:
        return VaultLockFileOutput

    def _run_sync(self, params: VaultLockFileInput) -> VaultLockFileOutput:
        src = resolve_approved_path(params.source_path, self._approved_dirs, must_exist=True)
        assert_not_reparse_point(src, label="Source file")
        if not src.is_file():
            raise ToolExecutionError(f"Source path '{src}' is not a regular file.")
        size = src.stat().st_size
        if size > _MAX_VAULT_FILE_BYTES:
            raise ToolExecutionError(
                f"File '{src.name}' ({size} bytes) exceeds 100 MB vault limit."
            )

        if params.output_path is not None:
            dst = resolve_approved_path(params.output_path, self._approved_dirs, must_exist=False)
            if dst.suffix.lower() != ".auravault":
                dst = dst.with_suffix(dst.suffix + ".auravault")
        else:
            raw_name = params.vault_name.strip() if params.vault_name else f"{src.name}.auravault"
            if not raw_name.lower().endswith(".auravault"):
                raw_name = f"{raw_name}.auravault"
            safe_name = validate_path_component(raw_name)
            self._vault_dir.mkdir(parents=True, exist_ok=True)
            dst = self._vault_dir / safe_name

        if dst.exists() and not params.overwrite:
            raise ToolExecutionError(f"Vault file '{dst}' already exists and overwrite=False.")

        plaintext = src.read_bytes()
        blob = encrypt_bytes_to_vault_blob(
            plaintext,
            passphrase=params.passphrase,
            original_name=src.name,
        )
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, dst)

        removed = False
        if params.remove_original:
            # Verify written vault container header before overwriting & deleting plaintext
            read_vault_header(dst.read_bytes())
            _secure_remove_file(src)
            removed = True

        return VaultLockFileOutput(
            source_path=str(src),
            vault_file_path=str(dst),
            vault_filename=dst.name,
            encrypted_bytes=len(blob),
            original_removed=removed,
        )

    async def execute(self, params: VaultLockFileInput) -> VaultLockFileOutput:
        return await asyncio.to_thread(self._run_sync, params)


class VaultUnlockFileTool(BaseTool[VaultUnlockFileInput, VaultUnlockFileOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        vault_directory: Path,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._vault_dir = vault_directory
        self._metadata = ToolMetadata(
            name="vault_unlock_file",
            description=(
                "Authenticate and decrypt a password-protected .auravault file from the "
                "local vault back into an approved output path."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[VaultUnlockFileInput]:
        return VaultUnlockFileInput

    @property
    def output_model(self) -> type[VaultUnlockFileOutput]:
        return VaultUnlockFileOutput

    def _run_sync(self, params: VaultUnlockFileInput) -> VaultUnlockFileOutput:
        if params.source_path is not None:
            vault_file = resolve_approved_path(
                params.source_path, self._approved_dirs, must_exist=True
            )
        elif params.vault_filename is not None:
            safe_name = validate_path_component(params.vault_filename.strip())
            vault_file = self._vault_dir / safe_name
            if not vault_file.exists() or not vault_file.is_file():
                raise ToolExecutionError(f"Vault file '{safe_name}' not found in local vault.")
        else:
            raise ToolExecutionError("Specify either 'vault_filename' or 'source_path'.")

        assert_not_reparse_point(vault_file, label="Vault file")
        out_path = resolve_approved_path(params.output_path, self._approved_dirs, must_exist=False)
        if out_path.exists() and not params.overwrite:
            raise ToolExecutionError(
                f"Output file '{out_path}' already exists and overwrite=False."
            )

        plaintext, meta = decrypt_vault_blob(vault_file.read_bytes(), passphrase=params.passphrase)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_bytes(plaintext)
        os.replace(tmp, out_path)

        return VaultUnlockFileOutput(
            vault_source=str(vault_file),
            output_path=str(out_path),
            original_name=str(meta.get("original_name", vault_file.stem)),
            bytes_written=len(plaintext),
        )

    async def execute(self, params: VaultUnlockFileInput) -> VaultUnlockFileOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_vault_ops_tools(
    *,
    approved_directories: Iterable[Path],
    vault_directory: Path,
) -> tuple[Tool, ...]:
    """Create password-protected local AES-256-GCM file vault tools."""
    return (
        VaultListFilesTool(vault_directory),
        VaultLockFileTool(approved_directories, vault_directory),
        VaultUnlockFileTool(approved_directories, vault_directory),
    )
