"""Shared filesystem security boundary for PolicyEngine and all path-using tools."""

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Iterator, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from aura.tools.exceptions import ToolExecutionError

_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

_WINERROR_NOT_FOUND = frozenset({2, 3, 123})

_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

_INVALID_COMPONENT_CHARS = frozenset(r'<>:"/\|?*')


class PathSecurityError(ToolExecutionError):
    """Raised when a filesystem path violates approved-directory security rules."""


class ReparseInspectionStatus(StrEnum):
    """Result of non-following reparse-point / symlink inspection."""

    NOT_REPARSE = "not_reparse"
    REPARSE_OR_SYMLINK = "reparse_or_symlink"
    NOT_FOUND = "not_found"
    INSPECTION_FAILED = "inspection_failed"


@dataclass(frozen=True, slots=True)
class WindowsFileIdentity:
    """Handle-backed Windows file identity used to detect redirects or swaps."""

    volume_serial_number: int
    file_index: int
    file_attributes: int

    @property
    def is_reparse_point(self) -> bool:
        """Return whether the inspected handle carries FILE_ATTRIBUTE_REPARSE_POINT."""
        return bool(self.file_attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


def _get_win32_kernel32() -> ctypes.WinDLL | None:
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


_KERNEL32 = _get_win32_kernel32()


def normalize_approved_roots(approved_directories: Sequence[Path]) -> tuple[Path, ...]:
    """Resolve and deduplicate configured approved root directories."""
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in approved_directories:
        resolved = Path(raw).expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return tuple(roots)


def _is_not_found_oserror(exc: OSError) -> bool:
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return True
    if exc.errno in (errno.ENOENT, errno.ENOTDIR):
        return True
    winerr = getattr(exc, "winerror", None)
    return winerr in _WINERROR_NOT_FOUND


def inspect_reparse_point(path: Path) -> ReparseInspectionStatus:
    """Inspect a path without following links, distinguishing NOT_FOUND from INSPECTION_FAILED."""
    st: os.stat_result | None = None
    lstat_not_found = False

    try:
        st = os.lstat(path)
    except OSError as exc:
        if _is_not_found_oserror(exc):
            lstat_not_found = True
        else:
            return ReparseInspectionStatus.INSPECTION_FAILED

    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            return ReparseInspectionStatus.REPARSE_OR_SYMLINK
        file_attrs = getattr(st, "st_file_attributes", 0)
        if file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return ReparseInspectionStatus.REPARSE_OR_SYMLINK
        reparse_tag = getattr(st, "st_reparse_tag", 0)
        if reparse_tag != 0:
            return ReparseInspectionStatus.REPARSE_OR_SYMLINK

    try:
        if path.is_symlink():
            return ReparseInspectionStatus.REPARSE_OR_SYMLINK
    except OSError as exc:
        if not _is_not_found_oserror(exc):
            return ReparseInspectionStatus.INSPECTION_FAILED

    is_junction_fn = getattr(os.path, "isjunction", None)
    if callable(is_junction_fn):
        try:
            if is_junction_fn(path):
                return ReparseInspectionStatus.REPARSE_OR_SYMLINK
        except OSError as exc:
            if not _is_not_found_oserror(exc):
                return ReparseInspectionStatus.INSPECTION_FAILED

    if _KERNEL32 is not None:
        ctypes.set_last_error(0)
        attrs = int(_KERNEL32.GetFileAttributesW(str(path)))
        if attrs == _INVALID_FILE_ATTRIBUTES:
            win_err = int(ctypes.get_last_error())
            if win_err in _WINERROR_NOT_FOUND and lstat_not_found:
                return ReparseInspectionStatus.NOT_FOUND
            return ReparseInspectionStatus.INSPECTION_FAILED
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return ReparseInspectionStatus.REPARSE_OR_SYMLINK
        return ReparseInspectionStatus.NOT_REPARSE

    if lstat_not_found:
        return ReparseInspectionStatus.NOT_FOUND
    return ReparseInspectionStatus.NOT_REPARSE


def is_reparse_point_or_symlink(path: Path, *, fail_closed: bool = True) -> bool:
    """Detect symlinks, Windows directory junctions, mount points, and reparse points.

    When ``fail_closed=True`` (default), inspection failures (such as AccessDenied
    or failed Win32 attribute queries) are treated conservatively as unsafe.
    """
    status = inspect_reparse_point(path)
    if status is ReparseInspectionStatus.REPARSE_OR_SYMLINK:
        return True
    if status is ReparseInspectionStatus.INSPECTION_FAILED:
        return fail_closed
    return False


def assert_not_reparse_point(path: Path, *, label: str = "Path") -> None:
    """Raise PathSecurityError if path is a reparse point/symlink or cannot be inspected."""
    status = inspect_reparse_point(path)
    if status is ReparseInspectionStatus.REPARSE_OR_SYMLINK:
        raise PathSecurityError(f"{label} '{path}' is a symbolic link, junction, or reparse point.")
    if status is ReparseInspectionStatus.INSPECTION_FAILED:
        raise PathSecurityError(
            f"{label} '{path}' could not be safely inspected for reparse points (fail-closed)."
        )


def get_windows_file_identity(path: Path) -> WindowsFileIdentity | None:
    """Return handle-backed Windows file identity without following reparse points."""
    if _KERNEL32 is None:
        return None
    handle = _KERNEL32.CreateFileW(
        str(path),
        0,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        return None
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _KERNEL32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            return None
        file_index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        return WindowsFileIdentity(
            volume_serial_number=int(info.dwVolumeSerialNumber),
            file_index=file_index,
            file_attributes=int(info.dwFileAttributes),
        )
    finally:
        _KERNEL32.CloseHandle(handle)


def validate_path_component(component: str) -> str:
    """Validate one path segment below an approved root against Windows hazards."""
    if not component or component == ".":
        return component
    if component == "..":
        raise PathSecurityError("Path must not contain parent traversal ('..').")
    if any(ord(ch) < 32 for ch in component):
        raise PathSecurityError(f"Path component {component!r} contains control characters.")
    if ":" in component:
        raise PathSecurityError(
            f"Path component '{component}' contains ':' (alternate data streams are forbidden)."
        )
    if any(ch in _INVALID_COMPONENT_CHARS for ch in component):
        raise PathSecurityError(
            f"Path component '{component}' contains invalid Windows filename characters."
        )
    if component.endswith((" ", ".")):
        raise PathSecurityError(
            f"Path component '{component}' must not end with a trailing dot or space."
        )
    stem = component.split(".", maxsplit=1)[0].lower()
    if stem in _RESERVED_WINDOWS_NAMES:
        raise PathSecurityError(
            f"Path component '{component}' uses a reserved Windows device name."
        )
    return component


def _validate_raw_path_syntax(raw_path: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise PathSecurityError("Path must be a non-empty string.")
    if "\x00" in raw_path:
        raise PathSecurityError("Path must not contain NUL bytes.")
    normalized_prefix = raw_path.replace("/", "\\")
    if normalized_prefix.startswith(("\\\\?\\", "\\\\.\\")):
        raise PathSecurityError(f"Device or extended path prefix is forbidden: '{raw_path}'.")

    candidate = Path(raw_path).expanduser()
    if ".." in candidate.parts:
        raise PathSecurityError(f"Path '{raw_path}' must not contain parent traversal ('..').")

    if sys.platform == "win32":
        if (candidate.drive or candidate.root) and not candidate.is_absolute():
            raise PathSecurityError(
                f"Drive-relative or root-relative Windows path '{raw_path}' is not allowed."
            )
    return candidate


def _match_deepest_root(
    lexical: Path,
    roots: tuple[Path, ...],
) -> tuple[Path, tuple[str, ...]] | None:
    """Match an absolute lexical path to the deepest approved root."""
    direct = [root for root in roots if lexical.is_relative_to(root)]
    if direct:
        chosen = max(direct, key=lambda r: len(r.parts))
        return chosen, lexical.relative_to(chosen).parts

    # Fallback for Windows 8.3 short-name ancestor prefixes above an approved root.
    best: tuple[Path, tuple[str, ...]] | None = None
    for root in roots:
        if len(lexical.parts) < len(root.parts):
            continue
        prefix = Path(*lexical.parts[: len(root.parts)])
        try:
            if prefix.resolve(strict=False) == root:
                if best is None or len(root.parts) > len(best[0].parts):
                    best = (root, lexical.parts[len(root.parts) :])
        except OSError:
            continue
    return best


def _walk_and_verify_under_root(root: Path, rel_parts: Sequence[str], raw_path: str) -> Path:
    """Verify root and every relative segment below root against reparse redirection."""
    root_status = inspect_reparse_point(root)
    if root_status is ReparseInspectionStatus.REPARSE_OR_SYMLINK:
        raise PathSecurityError(
            f"Approved root '{root}' is a symbolic link or reparse point and cannot be used."
        )
    if root_status is ReparseInspectionStatus.INSPECTION_FAILED:
        raise PathSecurityError(
            f"Approved root '{root}' could not be safely inspected (fail-closed)."
        )

    current = root
    for part in rel_parts:
        if part in ("", "."):
            continue
        validate_path_component(part)
        current = current / part
        status = inspect_reparse_point(current)
        if status is ReparseInspectionStatus.REPARSE_OR_SYMLINK:
            raise PathSecurityError(
                f"Path '{raw_path}' traverses a symbolic link, junction, or reparse point "
                f"at '{current.name}'."
            )
        if status is ReparseInspectionStatus.INSPECTION_FAILED:
            raise PathSecurityError(
                f"Path '{raw_path}' failed reparse-point safety inspection at '{current.name}'."
            )

    try:
        resolved = current.resolve(strict=False)
    except OSError as exc:
        raise PathSecurityError(f"Path '{raw_path}' could not be resolved safely.") from exc

    if not resolved.is_relative_to(root):
        raise PathSecurityError(f"Path '{raw_path}' resolves outside approved directories.")
    return resolved


def resolve_approved_path(
    raw_path: str | Path,
    approved_roots: Sequence[Path],
    *,
    must_exist: bool,
) -> Path:
    """Resolve and validate a path strictly within approved_roots without following redirects."""
    roots = normalize_approved_roots(approved_roots)
    if not roots:
        raise PathSecurityError("No approved directories are configured.")

    raw_str = str(raw_path)
    candidate = _validate_raw_path_syntax(raw_str)

    if candidate.is_absolute():
        lexical = Path(os.path.normpath(str(candidate)))
        matched = _match_deepest_root(lexical, roots)
        if matched is None:
            raise PathSecurityError(f"Path '{raw_str}' is outside approved directories.")
        chosen_root, rel_parts = matched
        resolved = _walk_and_verify_under_root(chosen_root, rel_parts, raw_str)
        if must_exist and not resolved.exists():
            raise PathSecurityError(f"Path '{raw_str}' does not exist.")
        return resolved

    rel_parts = tuple(part for part in candidate.parts if part not in ("", "."))
    for part in rel_parts:
        validate_path_component(part)

    if must_exist:
        for root in roots:
            assert_not_reparse_point(root, label="Approved root")
            current = root
            for part in rel_parts:
                current = current / part
                assert_not_reparse_point(current, label="Path segment")
            if current.exists():
                return _walk_and_verify_under_root(root, rel_parts, raw_str)
        raise PathSecurityError(f"Path '{raw_str}' was not found inside approved directories.")

    for root in roots:
        assert_not_reparse_point(root, label="Approved root")
        current = root
        for part in rel_parts:
            current = current / part
            assert_not_reparse_point(current, label="Path segment")

    return _walk_and_verify_under_root(roots[0], rel_parts, raw_str)


def is_path_within_approved_roots(
    candidate: str | Path,
    approved_roots: Sequence[Path],
) -> bool:
    """Boolean policy predicate sharing the exact same boundary rules as file tools."""
    roots = normalize_approved_roots(approved_roots)
    if not roots:
        return False

    try:
        raw_str = str(candidate)
        parsed = _validate_raw_path_syntax(raw_str)
        if parsed.is_absolute():
            resolve_approved_path(raw_str, roots, must_exist=False)
            return True

        rel_parts = tuple(part for part in parsed.parts if part not in ("", "."))
        for part in rel_parts:
            validate_path_component(part)

        for root in roots:
            if is_reparse_point_or_symlink(root, fail_closed=True):
                return False
            current = root
            for part in rel_parts:
                current = current / part
                if is_reparse_point_or_symlink(current, fail_closed=True):
                    return False

        return any(
            (root.joinpath(*rel_parts)).resolve(strict=False).is_relative_to(root) for root in roots
        )
    except PathSecurityError:
        return False


def iter_approved_files(root: Path) -> Iterator[Path]:
    """Deterministically yield regular files inside root without following reparse points."""
    canonical_root = root.expanduser().resolve()
    if not canonical_root.is_dir() or is_reparse_point_or_symlink(canonical_root, fail_closed=True):
        return

    stack: list[Path] = [canonical_root]
    while stack:
        current_dir = stack.pop()
        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda e: (e.name.lower(), e.name))
        except OSError:
            continue

        subdirs: list[Path] = []
        for entry in entries:
            entry_path = Path(entry.path)
            if is_reparse_point_or_symlink(entry_path, fail_closed=True):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    resolved_dir = entry_path.resolve()
                    if resolved_dir.is_relative_to(canonical_root):
                        subdirs.append(resolved_dir)
                elif entry.is_file(follow_symlinks=False):
                    resolved_file = entry_path.resolve()
                    if resolved_file.is_relative_to(canonical_root):
                        yield resolved_file
            except OSError:
                continue

        stack.extend(reversed(subdirs))


_SECRET_FILE_SUFFIXES = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".kdbx",
        ".ppk",
        ".jks",
        ".keystore",
        ".ovpn",
    }
)
_SECRET_EXACT_NAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials.json",
        "client_secret.json",
        "service_account.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "secrets.toml",
        ".netrc",
        "_netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        ".htpasswd",
        "master.key",
        "vault.json",
        "aura_vault.json",
        "token.json",
        "tokens.json",
        "kubeconfig",
    }
)
_SECRET_PRIVATE_KEY_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")

SECRET_FILE_RIPGREP_EXCLUDE_GLOBS: tuple[str, ...] = (
    "!.env",
    "!.env.*",
    "!*.pem",
    "!*.key",
    "!*.p12",
    "!*.pfx",
    "!*.kdbx",
    "!*.ppk",
    "!*.jks",
    "!*.keystore",
    "!*.ovpn",
    "!id_rsa",
    "!id_rsa.*",
    "!id_ed25519",
    "!id_ed25519.*",
    "!id_ecdsa",
    "!id_ecdsa.*",
    "!id_dsa",
    "!id_dsa.*",
    "!credentials.json",
    "!client_secret.json",
    "!service_account.json",
    "!secrets.json",
    "!secrets.yaml",
    "!secrets.yml",
    "!secrets.toml",
    "!.netrc",
    "!_netrc",
    "!.npmrc",
    "!.pypirc",
    "!.git-credentials",
    "!.htpasswd",
    "!master.key",
    "!vault.json",
    "!aura_vault.json",
    "!token.json",
    "!tokens.json",
    "!kubeconfig",
    "!.ssh/**",
    "!.gnupg/**",
    "!.aws/credentials",
    "!.kube/config",
)


def is_secret_file_path(path: Path | str) -> bool:
    """Return True when path targets a .env, private key, keystore, or credential file."""
    candidate = Path(path)
    name = candidate.name.lower()
    if not name:
        return False

    if name == ".env" or name.startswith(".env."):
        return True
    if name in _SECRET_EXACT_NAMES:
        return True
    if any(name.endswith(suffix) for suffix in _SECRET_FILE_SUFFIXES):
        return True
    if any(
        name == prefix or (name.startswith(f"{prefix}.") and not name.endswith(".pub"))
        for prefix in _SECRET_PRIVATE_KEY_PREFIXES
    ):
        return True

    parts_lower = tuple(part.lower() for part in candidate.parts)
    parent_parts = parts_lower[:-1]
    if ".gnupg" in parent_parts:
        return True
    if ".ssh" in parent_parts and not name.endswith(".pub") and name != "known_hosts":
        return True
    if ".aws" in parent_parts and name == "credentials":
        return True
    if ".kube" in parent_parts and name == "config":
        return True
    return False


def assert_not_secret_file(path: Path | str, *, label: str = "File") -> None:
    """Raise PathSecurityError if path matches a blocked secret or credential file."""
    candidate = Path(path)
    if is_secret_file_path(candidate):
        raise PathSecurityError(f"{label} '{candidate.name}' is blocked by secret-file protection.")
