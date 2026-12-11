"""Local authentication service for AURA AI desktop sign-in."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AuthResult:
    """Outcome of a sign-in or registration attempt."""

    ok: bool
    message: str
    username: str = ""


class LocalAuthService:
    """Stores salted scrypt password hashes in the local AURA data directory."""

    def __init__(self, auth_file: Path | None = None) -> None:
        default_dir = (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "AURA AI"
        )
        self._auth_file = auth_file or (default_dir / "auth_users.json")

    def _load_users(self) -> dict[str, dict[str, str]]:
        if not self._auth_file.exists():
            return {}
        data = json.loads(self._auth_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def _save_users(self, users: dict[str, dict[str, str]]) -> None:
        self._auth_file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(users, indent=2, sort_keys=True)
        self._auth_file.write_text(payload, encoding="utf-8")

    @staticmethod
    def _hash_password(password: str, salt: bytes) -> str:
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=2**14,
            r=8,
            p=1,
            dklen=64,
        )
        return base64.b64encode(digest).decode("ascii")

    def register_user(self, identifier: str, password: str) -> AuthResult:
        """Create a local account if no user with that username/email exists."""
        key = identifier.strip().lower()
        if not key or len(password) < 8:
            return AuthResult(False, "Use a valid username/email and at least 8 characters.")

        users = self._load_users()
        if key in users:
            return AuthResult(False, "An account with that username or email already exists.")

        salt = os.urandom(16)
        users[key] = {
            "display_name": identifier.strip(),
            "salt": base64.b64encode(salt).decode("ascii"),
            "hash": self._hash_password(password, salt),
        }
        self._save_users(users)
        return AuthResult(True, "Account created.", username=identifier.strip())

    def reset_password(self, identifier: str, new_password: str) -> AuthResult:
        """Replace the password hash for an existing local account."""
        key = identifier.strip().lower()
        if not key or len(new_password) < 8:
            return AuthResult(False, "Use a valid username/email and at least 8 characters.")

        users = self._load_users()
        record = users.get(key)
        if record is None:
            return AuthResult(False, "No local account found for that username or email.")

        salt = os.urandom(16)
        display_name = str(record.get("display_name") or identifier.strip())
        users[key] = {
            "display_name": display_name,
            "salt": base64.b64encode(salt).decode("ascii"),
            "hash": self._hash_password(new_password, salt),
        }
        self._save_users(users)
        return AuthResult(True, "Password updated.", username=display_name)

    def authenticate(self, identifier: str, password: str) -> AuthResult:
        """Verify credentials against the local user store."""
        key = identifier.strip().lower()
        if not key or not password:
            return AuthResult(False, "Enter both username/email and password.")

        users = self._load_users()
        record = users.get(key)
        if record is None:
            return AuthResult(False, "No local account found. Click Create account first.")

        try:
            salt = base64.b64decode(record["salt"].encode("ascii"))
            expected_b64 = record["hash"]
        except Exception as exc:
            return AuthResult(False, f"Stored credential record is invalid: {exc}")

        actual_b64 = self._hash_password(password, salt)
        if not hmac.compare_digest(actual_b64, expected_b64):
            return AuthResult(False, "Invalid password.")

        display_name = str(record.get("display_name") or identifier.strip())
        return AuthResult(True, "Authenticated.", username=display_name)
