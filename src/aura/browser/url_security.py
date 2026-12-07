"""Strict URL, domain-boundary, SSRF, and sensitive-form-field security checks."""

import ipaddress
import re
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

from aura.browser.contracts import BrowserSecurityError, normalize_domain_pattern

_BLOCKED_SCHEMES = frozenset(
    {
        "file",
        "javascript",
        "data",
        "vbscript",
        "blob",
        "chrome",
        "edge",
        "about",
        "ftp",
        "ws",
        "wss",
    }
)

_LOCAL_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})

_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")

_SENSITIVE_FIELD_RE = re.compile(
    r"(password|passwd|pwd|passcode|pin|otp|totp|2fa|mfa|cvv|cvc|"
    r"card[_-]?num|credit[_-]?card|ssn|social[_-]?security|secret|"
    r"api[_-]?key|access[_-]?token|private[_-]?key|seed[_-]?phrase)",
    re.IGNORECASE,
)


def _is_forbidden_ip_or_local_host(hostname: str) -> tuple[bool, str]:
    """Block loopback, RFC 1918 private, link-local/metadata, and local-only hostnames."""
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True, "URL host is empty."

    if host in _LOCAL_HOSTNAMES or any(host.endswith(suffix) for suffix in _LOCAL_SUFFIXES):
        return True, f"Host '{host}' targets a local/internal network address."

    bare_ip = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ip_obj = ipaddress.ip_address(bare_ip)
    except ValueError:
        return False, ""

    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True, f"IP address '{bare_ip}' is a forbidden non-public/internal destination."

    return False, ""


def host_matches_domain(hostname: str, domain_pattern: str) -> bool:
    """Return True if hostname equals domain_pattern or is a strict subdomain of it."""
    host = normalize_domain_pattern(hostname)
    pattern = normalize_domain_pattern(domain_pattern)
    if not host or not pattern:
        return False
    return host == pattern or host.endswith(f".{pattern}")


def extract_domain(raw_url: str) -> str:
    """Extract normalized lowercase hostname from a URL string."""
    parsed = urlsplit(raw_url.strip())
    return (parsed.hostname or "").strip().lower().rstrip(".")


def is_url_allowed(
    raw_url: str,
    *,
    allowed_domains: Iterable[str] = (),
    blocked_domains: Iterable[str] = (),
    allow_http: bool = False,
) -> tuple[bool, str]:
    """Evaluate deterministically whether a URL is permitted by browser security policy."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return False, "URL must be a non-empty string."

    cleaned = raw_url.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return False, "URL contains forbidden control characters."

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        return False, f"Malformed URL: {exc}"

    scheme = parsed.scheme.lower()
    if scheme in _BLOCKED_SCHEMES:
        return False, f"URL scheme '{scheme}:' is blocked by browser security policy."
    if scheme == "http" and not allow_http:
        return False, "Plain HTTP URLs are disabled by policy (HTTPS required)."
    if scheme not in {"https", "http"}:
        return False, f"Unsupported URL scheme '{scheme or '<missing>'}'."

    if parsed.username is not None or parsed.password is not None:
        return False, "URLs containing embedded credentials are forbidden."

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False, "URL must specify a valid hostname."

    try:
        _ = parsed.port
    except ValueError:
        return False, "URL contains an invalid port."

    forbidden_ip, reason = _is_forbidden_ip_or_local_host(hostname)
    if forbidden_ip:
        return False, reason

    blocked_norm = tuple(d for raw in blocked_domains if (d := normalize_domain_pattern(str(raw))))
    for blocked in blocked_norm:
        if host_matches_domain(hostname, blocked):
            return False, f"Domain '{hostname}' is explicitly blocked by policy ('{blocked}')."

    allowed_norm = tuple(d for raw in allowed_domains if (d := normalize_domain_pattern(str(raw))))
    if not allowed_norm:
        return (
            False,
            f"Domain '{hostname}' denied because no browser_allowed_domains are configured.",
        )

    if not any(host_matches_domain(hostname, allowed) for allowed in allowed_norm):
        return (
            False,
            f"Domain '{hostname}' is not in the configured browser_allowed_domains allowlist.",
        )

    return True, "URL permitted by browser policy."


def validate_and_normalize_url(
    raw_url: str,
    *,
    allowed_domains: Iterable[str] = (),
    blocked_domains: Iterable[str] = (),
    allow_http: bool = False,
) -> str:
    """Validate a URL against all browser security boundaries and return normalized URL."""
    ok, reason = is_url_allowed(
        raw_url,
        allowed_domains=allowed_domains,
        blocked_domains=blocked_domains,
        allow_http=allow_http,
    )
    if not ok:
        raise BrowserSecurityError(reason)

    parsed = urlsplit(raw_url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and not (
        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    ):
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    return urlunsplit((scheme, netloc, path, parsed.query, parsed.fragment))


def is_sensitive_form_field(selector: str, field_name: str = "") -> bool:
    """Return True if a CSS selector or field label targets credentials, OTPs, or payment data."""
    combined = f"{selector} {field_name}"
    if "type=password" in combined.lower().replace('"', "").replace("'", "").replace(" ", ""):
        return True
    return bool(_SENSITIVE_FIELD_RE.search(combined))
