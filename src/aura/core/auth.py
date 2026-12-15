"""Hardened local authentication, email verification, and Google OAuth for AURA AI."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import smtplib
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

_COMMON_DOMAIN_TYPOS: dict[str, str] = {
    "gmai.com": "gmail.com",
    "gmial.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gmal.com": "gmail.com",
    "gmali.com": "gmail.com",
    "gnail.com": "gmail.com",
    "gmail.co": "gmail.com",
    "gmail.con": "gmail.com",
    "gmail.cm": "gmail.com",
    "gmail.om": "gmail.com",
    "yaho.com": "yahoo.com",
    "yhoo.com": "yahoo.com",
    "yahoo.con": "yahoo.com",
    "hotmial.com": "hotmail.com",
    "hotmal.com": "hotmail.com",
    "hotmail.con": "hotmail.com",
    "outlok.com": "outlook.com",
    "outllok.com": "outlook.com",
    "outlook.con": "outlook.com",
    "icloud.con": "icloud.com",
    "icoud.com": "icloud.com",
    "protonmial.com": "protonmail.com",
    "live.con": "live.com",
}

_BLOCKED_DOMAINS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "test.com",
        "fake.com",
        "invalid",
        "localhost",
        "mailinator.com",
        "guerrillamail.com",
        "10minutemail.com",
        "tempmail.com",
    }
)

_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_MAX_FAILED_ATTEMPTS = 5
_LOCKOUT_SECONDS = 300
_OTP_TTL_SECONDS = 600


@dataclass(frozen=True)
class AuthResult:
    """Outcome of a sign-in, registration, OTP, OAuth, or password-reset attempt."""

    ok: bool
    message: str
    username: str = ""
    recovery_key: str = ""


def _read_dotenv_map(env_file: Path | None = None) -> dict[str, str]:
    """Load simple KEY=VALUE pairs from .env without overriding os.environ."""
    candidates = [env_file] if env_file is not None else [Path.cwd() / ".env"]
    values: dict[str, str] = {}
    for candidate in candidates:
        if candidate is None or not candidate.is_file():
            continue
        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("\"'")
            if key:
                values[key] = val
    return values


def _check_domain_has_mx(domain: str, timeout: float = 4.0) -> bool:
    """Verify via DNS MX lookup that a domain is configured to receive email."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["nslookup", "-type=MX", domain],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=creationflags,
        )
    except OSError, subprocess.TimeoutExpired:
        return False

    combined = f"{proc.stdout}\n{proc.stderr}"
    if re.search(r"non-existent\s+domain|can't\s+find|nxdomain", combined, re.IGNORECASE):
        return False
    return bool(re.search(r"mail\s+exchanger\s*=|mx\s+preference\s*=", combined, re.IGNORECASE))


class LocalAuthService:
    """Local-first authentication with Recovery Keys, Owner Lock, MX/OTP checks, and Google PKCE."""

    def __init__(
        self,
        auth_file: Path | None = None,
        *,
        verify_email_dns: bool = True,
        env_file: Path | None = None,
    ) -> None:
        default_dir = (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "AURA AI"
        )
        self._auth_file = auth_file or (default_dir / "auth_users.json")
        self._verify_email_dns = verify_email_dns
        self._env_file = env_file
        self._pending_otps: dict[tuple[str, str], dict[str, object]] = {}

    def _get_config(self, key: str, default: str = "") -> str:
        val = os.environ.get(key)
        if val is not None and val.strip():
            return val.strip()
        return _read_dotenv_map(self._env_file).get(key, default).strip()

    def _load_users(self) -> dict[str, dict[str, object]]:
        if not self._auth_file.exists():
            return {}
        data = json.loads(self._auth_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def _save_users(self, users: dict[str, dict[str, object]]) -> None:
        self._auth_file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(users, indent=2, sort_keys=True)
        self._auth_file.write_text(payload, encoding="utf-8")

    def has_accounts(self) -> bool:
        """Return True if at least one local account is already registered."""
        return bool(self._load_users())

    def smtp_configured(self) -> bool:
        """Return True when SMTP settings exist in environment or .env for real OTP delivery."""
        return bool(
            self._get_config("AURA_SMTP_HOST")
            and self._get_config("AURA_SMTP_USER")
            and self._get_config("AURA_SMTP_PASSWORD")
        )

    def google_oauth_configured(self) -> bool:
        """Return True when a Google Desktop OAuth Client ID is configured."""
        return bool(self._get_config("AURA_GOOGLE_CLIENT_ID"))

    @staticmethod
    def _hash_secret(secret_text: str, salt: bytes) -> str:
        digest = hashlib.scrypt(
            secret_text.encode("utf-8"),
            salt=salt,
            n=2**14,
            r=8,
            p=1,
            dklen=64,
        )
        return base64.b64encode(digest).decode("ascii")

    @staticmethod
    def _generate_recovery_key() -> str:
        groups = ["".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(4)) for _ in range(4)]
        return "AURA-" + "-".join(groups)

    @staticmethod
    def _normalize_recovery_key(raw_key: str) -> str:
        return re.sub(r"\s+", "", raw_key).upper()

    def validate_email_address(
        self,
        email: str,
        *,
        check_dns: bool | None = None,
    ) -> tuple[bool, str]:
        """Validate email syntax, reject domain typos/fake domains, and verify DNS MX records."""
        cleaned = email.strip().lower()
        if not cleaned or "@" not in cleaned:
            return False, "Enter a valid email address (for example, name@gmail.com)."
        if not _EMAIL_RE.match(cleaned):
            return False, "Email address format is invalid."

        local_part, domain = cleaned.rsplit("@", 1)
        if local_part.startswith(".") or local_part.endswith(".") or ".." in local_part:
            return False, "Email username contains invalid dot placement."

        tld = domain.rsplit(".", 1)[-1]
        if len(tld) < 2 or not tld.isalpha():
            return False, f"Email domain '{domain}' has an invalid top-level domain."

        suggested = _COMMON_DOMAIN_TYPOS.get(domain)
        if suggested is not None:
            return False, f"Invalid email domain '{domain}'. Did you mean '{suggested}'?"

        if domain in _BLOCKED_DOMAINS:
            return False, f"Disposable or placeholder email domain '{domain}' is not allowed."

        run_dns = self._verify_email_dns if check_dns is None else check_dns
        if run_dns and not _check_domain_has_mx(domain):
            return (
                False,
                f"Email domain '{domain}' cannot receive mail (no valid DNS MX record found).",
            )
        return True, cleaned

    def _verify_owner_password(
        self,
        users: dict[str, dict[str, object]],
        owner_password: str,
    ) -> bool:
        if not owner_password:
            return False
        owners = [rec for rec in users.values() if rec.get("role") == "owner"]
        candidates = owners if owners else list(users.values())
        for rec in candidates:
            salt_b64 = rec.get("salt")
            expected_b64 = rec.get("hash")
            if not isinstance(salt_b64, str) or not isinstance(expected_b64, str):
                continue
            try:
                salt = base64.b64decode(salt_b64.encode("ascii"))
            except Exception:
                continue
            actual_b64 = self._hash_secret(owner_password, salt)
            if hmac.compare_digest(actual_b64, expected_b64):
                return True
        return False

    def send_email_otp(self, email: str, purpose: str = "register") -> AuthResult:
        """Send a 6-digit expiring verification code via configured SMTP."""
        valid, normalized_or_msg = self.validate_email_address(email)
        if not valid:
            return AuthResult(False, normalized_or_msg)
        normalized = normalized_or_msg

        if purpose == "reset":
            users = self._load_users()
            if normalized not in users:
                return AuthResult(False, "No local account found for that email address.")

        if not self.smtp_configured():
            return AuthResult(
                False,
                "SMTP email verification is not configured. Set AURA_SMTP_HOST, AURA_SMTP_USER, "
                "and AURA_SMTP_PASSWORD in .env to send email OTP codes.",
            )

        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = os.urandom(16)
        code_hash = hashlib.sha256(salt + code.encode("utf-8")).hexdigest()
        self._pending_otps[(normalized, purpose)] = {
            "salt": salt,
            "hash": code_hash,
            "expires_at": time.time() + _OTP_TTL_SECONDS,
            "attempts": 0,
        }

        host = self._get_config("AURA_SMTP_HOST")
        port = int(self._get_config("AURA_SMTP_PORT", "587") or "587")
        user = self._get_config("AURA_SMTP_USER")
        password = self._get_config("AURA_SMTP_PASSWORD")
        sender = self._get_config("AURA_SMTP_FROM", user)

        msg = EmailMessage()
        msg["Subject"] = f"AURA AI Verification Code ({purpose.title()})"
        msg["From"] = sender
        msg["To"] = normalized
        msg.set_content(
            f"Your AURA AI verification code is: {code}\n\n"
            f"This code expires in 10 minutes. If you did not request this, ignore this email."
        )

        try:
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=15) as server:
                    server.login(user, password)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=15) as server:
                    server.starttls()
                    server.login(user, password)
                    server.send_message(msg)
        except Exception as exc:
            self._pending_otps.pop((normalized, purpose), None)
            return AuthResult(False, f"Failed to send verification email: {exc}")

        return AuthResult(True, f"Verification code sent to {normalized}.", username=normalized)

    def verify_email_otp(self, email: str, purpose: str, code: str) -> AuthResult:
        """Verify and consume a pending 6-digit email OTP code."""
        key = (email.strip().lower(), purpose)
        entry = self._pending_otps.get(key)
        if entry is None:
            return AuthResult(False, "No active verification code. Click Send Code first.")

        if time.time() > float(entry["expires_at"]):
            self._pending_otps.pop(key, None)
            return AuthResult(False, "Verification code expired. Request a new code.")

        attempts = int(entry["attempts"])
        if attempts >= _MAX_FAILED_ATTEMPTS:
            self._pending_otps.pop(key, None)
            return AuthResult(False, "Too many invalid verification codes. Request a new code.")

        cleaned_code = re.sub(r"\s+", "", code)
        salt = entry["salt"]
        expected_hash = str(entry["hash"])
        if not isinstance(salt, bytes):
            self._pending_otps.pop(key, None)
            return AuthResult(False, "Verification state corrupted. Request a new code.")

        actual_hash = hashlib.sha256(salt + cleaned_code.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual_hash, expected_hash):
            entry["attempts"] = attempts + 1
            return AuthResult(False, "Invalid verification code.")

        self._pending_otps.pop(key, None)
        return AuthResult(True, "Email verified.", username=email.strip().lower())

    def register_user(
        self,
        identifier: str,
        password: str,
        *,
        owner_password: str = "",
        otp_code: str = "",
    ) -> AuthResult:
        """Create a verified local account with Single-Owner lock and a one-time Recovery Key."""
        valid_email, normalized_or_msg = self.validate_email_address(identifier)
        if not valid_email:
            return AuthResult(False, normalized_or_msg)
        key = normalized_or_msg

        if len(password) < 8 or not password.strip():
            return AuthResult(False, "Password must be at least 8 non-space characters.")

        users = self._load_users()
        if key in users:
            return AuthResult(False, "An account with that email already exists.")

        is_first_account = len(users) == 0
        if not is_first_account:
            if not self._verify_owner_password(users, owner_password):
                return AuthResult(
                    False,
                    "An owner account already exists on this device. Enter the existing owner's "
                    "password to authorize creating an additional account.",
                )

        email_verified = False
        if self.smtp_configured():
            otp_result = self.verify_email_otp(key, "register", otp_code)
            if not otp_result.ok:
                return otp_result
            email_verified = True

        salt = os.urandom(16)
        recovery_key = self._generate_recovery_key()
        recovery_salt = os.urandom(16)

        users[key] = {
            "display_name": key,
            "role": "owner" if is_first_account else "member",
            "auth_provider": "local",
            "email_verified": email_verified,
            "salt": base64.b64encode(salt).decode("ascii"),
            "hash": self._hash_secret(password, salt),
            "recovery_salt": base64.b64encode(recovery_salt).decode("ascii"),
            "recovery_hash": self._hash_secret(
                self._normalize_recovery_key(recovery_key),
                recovery_salt,
            ),
            "failed_attempts": 0,
            "lockout_until": 0.0,
        }
        self._save_users(users)
        return AuthResult(
            True,
            "Account created. Save your Recovery Key now — it is required to reset your password.",
            username=key,
            recovery_key=recovery_key,
        )

    def reset_password(
        self,
        identifier: str,
        new_password: str,
        *,
        recovery_key: str = "",
        otp_code: str = "",
    ) -> AuthResult:
        """Reset password only after verifying the account's Recovery Key or Email OTP."""
        key = identifier.strip().lower()
        if not key or len(new_password) < 8 or not new_password.strip():
            return AuthResult(
                False,
                "Enter your account email and a new password (at least 8 characters).",
            )

        users = self._load_users()
        record = users.get(key)
        if record is None:
            return AuthResult(False, "No local account found for that email.")

        now = time.time()
        lockout_until = float(record.get("lockout_until") or 0.0)
        if lockout_until > now:
            remaining = int(lockout_until - now) + 1
            return AuthResult(
                False,
                f"Account temporarily locked after repeated failures. Try again in {remaining}s.",
            )

        verified = False
        if otp_code.strip():
            if not self.smtp_configured():
                return AuthResult(False, "Email OTP reset requires SMTP configuration in .env.")
            otp_res = self.verify_email_otp(key, "reset", otp_code)
            if not otp_res.ok:
                self._record_failed_attempt(users, key, record)
                return otp_res
            verified = True
        elif recovery_key.strip():
            rec_salt_b64 = record.get("recovery_salt")
            rec_hash_b64 = record.get("recovery_hash")
            if not isinstance(rec_salt_b64, str) or not isinstance(rec_hash_b64, str):
                return AuthResult(
                    False,
                    "This legacy account has no Recovery Key set. Sign in with your existing "
                    "password or remove auth_users.json to set up a secured owner account.",
                )
            try:
                rec_salt = base64.b64decode(rec_salt_b64.encode("ascii"))
            except Exception:
                return AuthResult(False, "Stored recovery key metadata is invalid.")
            candidate_hash = self._hash_secret(
                self._normalize_recovery_key(recovery_key),
                rec_salt,
            )
            if not hmac.compare_digest(candidate_hash, rec_hash_b64):
                self._record_failed_attempt(users, key, record)
                return AuthResult(False, "Invalid Recovery Key. Password was not changed.")
            verified = True

        if not verified:
            return AuthResult(
                False,
                "Verification required: enter your Recovery Key (or an Email OTP code if SMTP is "
                "configured) to reset your password.",
            )

        salt = os.urandom(16)
        new_recovery_key = self._generate_recovery_key()
        new_recovery_salt = os.urandom(16)
        display_name = str(record.get("display_name") or key)

        record["display_name"] = display_name
        record["salt"] = base64.b64encode(salt).decode("ascii")
        record["hash"] = self._hash_secret(new_password, salt)
        record["recovery_salt"] = base64.b64encode(new_recovery_salt).decode("ascii")
        record["recovery_hash"] = self._hash_secret(
            self._normalize_recovery_key(new_recovery_key),
            new_recovery_salt,
        )
        record["failed_attempts"] = 0
        record["lockout_until"] = 0.0
        users[key] = record
        self._save_users(users)
        return AuthResult(
            True,
            "Password updated and Recovery Key rotated. Save your new Recovery Key now.",
            username=display_name,
            recovery_key=new_recovery_key,
        )

    def _record_failed_attempt(
        self,
        users: dict[str, dict[str, object]],
        key: str,
        record: dict[str, object],
    ) -> None:
        attempts = int(record.get("failed_attempts") or 0) + 1
        record["failed_attempts"] = attempts
        if attempts >= _MAX_FAILED_ATTEMPTS:
            record["lockout_until"] = time.time() + _LOCKOUT_SECONDS
            record["failed_attempts"] = 0
        users[key] = record
        self._save_users(users)

    def authenticate(self, identifier: str, password: str) -> AuthResult:
        """Verify credentials against the local user store with brute-force lockout."""
        key = identifier.strip().lower()
        if not key or not password:
            return AuthResult(False, "Enter both email and password.")

        users = self._load_users()
        record = users.get(key)
        if record is None:
            return AuthResult(False, "No local account found. Click Create account first.")

        now = time.time()
        lockout_until = float(record.get("lockout_until") or 0.0)
        if lockout_until > now:
            remaining = int(lockout_until - now) + 1
            return AuthResult(
                False,
                f"Account temporarily locked after failed attempts. Try again in {remaining}s.",
            )

        salt_b64 = record.get("salt")
        expected_b64 = record.get("hash")
        if not isinstance(salt_b64, str) or not isinstance(expected_b64, str):
            if record.get("auth_provider") == "google":
                return AuthResult(
                    False,
                    "This account uses Google Sign-In. Click 'Continue with Google' instead.",
                )
            return AuthResult(False, "Stored credential record is invalid.")

        try:
            salt = base64.b64decode(salt_b64.encode("ascii"))
        except Exception as exc:
            return AuthResult(False, f"Stored credential record is invalid: {exc}")

        actual_b64 = self._hash_secret(password, salt)
        if not hmac.compare_digest(actual_b64, expected_b64):
            self._record_failed_attempt(users, key, record)
            return AuthResult(False, "Invalid password.")

        if record.get("failed_attempts") or record.get("lockout_until"):
            record["failed_attempts"] = 0
            record["lockout_until"] = 0.0
            users[key] = record
            self._save_users(users)

        display_name = str(record.get("display_name") or identifier.strip())
        return AuthResult(True, "Authenticated.", username=display_name)

    def complete_google_identity(self, email: str, *, email_verified: bool) -> AuthResult:
        """Authorize a verified Google OIDC email against AURA's single-owner policy."""
        if not email_verified:
            return AuthResult(False, "Google account email is not verified.")

        valid, normalized_or_msg = self.validate_email_address(email, check_dns=False)
        if not valid:
            return AuthResult(False, normalized_or_msg)
        key = normalized_or_msg

        users = self._load_users()
        if not users:
            recovery_key = self._generate_recovery_key()
            recovery_salt = os.urandom(16)
            users[key] = {
                "display_name": key,
                "role": "owner",
                "auth_provider": "google",
                "email_verified": True,
                "recovery_salt": base64.b64encode(recovery_salt).decode("ascii"),
                "recovery_hash": self._hash_secret(
                    self._normalize_recovery_key(recovery_key),
                    recovery_salt,
                ),
                "failed_attempts": 0,
                "lockout_until": 0.0,
            }
            self._save_users(users)
            return AuthResult(
                True,
                "Signed in with Google and registered as device owner.",
                username=key,
                recovery_key=recovery_key,
            )

        if key not in users:
            return AuthResult(
                False,
                f"Google account '{key}' is not authorized on this PC. Sign in with your "
                "registered owner account.",
            )

        record = users[key]
        record["email_verified"] = True
        users[key] = record
        self._save_users(users)
        return AuthResult(
            True,
            "Authenticated with Google.",
            username=str(record.get("display_name") or key),
        )

    def authenticate_google(self, timeout_seconds: float = 120.0) -> AuthResult:
        """Run Desktop OAuth 2.0 (PKCE S256 + 127.0.0.1 loopback) against Google."""
        client_id = self._get_config("AURA_GOOGLE_CLIENT_ID")
        client_secret = self._get_config("AURA_GOOGLE_CLIENT_SECRET")
        if not client_id:
            return AuthResult(
                False,
                "Google Sign-In is not configured yet.\n\n"
                "To enable real Google Sign-In:\n"
                "1. Open Google Cloud Console -> APIs & Services -> Credentials.\n"
                "2. Create an OAuth Client ID of type 'Desktop app'.\n"
                "3. Add AURA_GOOGLE_CLIENT_ID=<your-client-id> (and optional "
                "AURA_GOOGLE_CLIENT_SECRET=<secret>) to your .env file and restart AURA.",
            )

        state = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )

        callback_result: dict[str, str] = {}
        done_event = threading.Event()

        class _CallbackHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                callback_result["state"] = qs.get("state", [""])[0]
                callback_result["code"] = qs.get("code", [""])[0]
                callback_result["error"] = qs.get("error", [""])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                body = (
                    "<html><body style='font-family:Segoe UI;background:#070B14;color:#F8FAFC;"
                    "text-align:center;padding:48px'><h2>AURA AI Sign-In Complete</h2>"
                    "<p>You may close this tab and return to AURA AI.</p></body></html>"
                )
                self.wfile.write(body.encode("utf-8"))
                done_event.set()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        server = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        try:
            auth_params = urllib.parse.urlencode(
                {
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "scope": "openid email profile",
                    "state": state,
                    "code_challenge": code_challenge,
                    "code_challenge_method": "S256",
                    "prompt": "select_account",
                }
            )
            auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{auth_params}"
            if not webbrowser.open(auth_url):
                return AuthResult(False, "Could not launch the system browser for Google Sign-In.")

            if not done_event.wait(timeout=timeout_seconds):
                return AuthResult(False, "Google Sign-In timed out waiting for browser callback.")
        finally:
            server.shutdown()
            server.server_close()

        if callback_result.get("error"):
            return AuthResult(
                False, f"Google Sign-In cancelled or failed: {callback_result['error']}"
            )
        if not hmac.compare_digest(callback_result.get("state", ""), state):
            return AuthResult(False, "Google Sign-In state mismatch (possible CSRF).")
        code = callback_result.get("code", "")
        if not code:
            return AuthResult(False, "Google did not return an authorization code.")

        token_payload: dict[str, str] = {
            "code": code,
            "client_id": client_id,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        if client_secret:
            token_payload["client_secret"] = client_secret

        token_req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=urllib.parse.urlencode(token_payload).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(token_req, timeout=15) as resp:
                token_data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            return AuthResult(False, f"Google token exchange failed: {exc}")

        access_token = str(token_data.get("access_token") or "")
        if not access_token:
            return AuthResult(False, "Google did not return an access token.")

        userinfo_req = urllib.request.Request(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(userinfo_req, timeout=15) as resp:
                userinfo = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            return AuthResult(False, f"Failed to verify Google profile: {exc}")

        return self.complete_google_identity(
            str(userinfo.get("email") or ""),
            email_verified=bool(userinfo.get("email_verified")),
        )
