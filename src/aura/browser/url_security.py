"""Strict URL, domain-boundary, SSRF, and sensitive-form-field security checks."""

import ipaddress
import re
import socket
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
    r"(password|passwd|pwd|passcode|pin|otp|totp|2fa|mfa|one[_-]?time[_-]?code|"
    r"cvv|cvc|cc[_-]?(?:num|number|csc|exp|code|name)|cardholder|"
    r"card[_-]?num|credit[_-]?card|iban|routing[_-]?num|bank[_-]?account|"
    r"ssn|social[_-]?security|secret|api[_-]?key|access[_-]?token|"
    r"private[_-]?key|seed[_-]?phrase)",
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

    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            candidates.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            candidates.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            candidates.extend(ip_obj.teredo)

    for check_ip in candidates:
        if (
            not check_ip.is_global
            or check_ip.is_loopback
            or check_ip.is_private
            or check_ip.is_link_local
            or check_ip.is_multicast
            or check_ip.is_reserved
            or check_ip.is_unspecified
        ):
            return True, f"IP address '{bare_ip}' is a forbidden non-public/internal destination."

    return False, ""


is_forbidden_ip_or_local_host = _is_forbidden_ip_or_local_host


def check_resolved_host_ips(hostname: str) -> tuple[bool, str]:
    """Resolve hostname via DNS and reject any non-public/internal IP answers."""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError as exc:
        return False, f"DNS resolution failed for host '{hostname}': {exc}"
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        forbidden, reason = _is_forbidden_ip_or_local_host(ip_str)
        if forbidden:
            return False, f"Host '{hostname}' resolved to forbidden address: {reason}"
    return True, ""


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
    resolve_dns: bool = False,
    allow_unrestricted_domains: bool = False,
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
        if not allow_unrestricted_domains:
            return (
                False,
                f"Domain '{hostname}' denied because no browser_allowed_domains are configured.",
            )
    elif not any(host_matches_domain(hostname, allowed) for allowed in allowed_norm):
        return (
            False,
            f"Domain '{hostname}' is not in the configured browser_allowed_domains allowlist.",
        )

    if resolve_dns:
        dns_ok, dns_reason = check_resolved_host_ips(hostname)
        if not dns_ok:
            return False, dns_reason

    return True, "URL permitted by browser policy."


def validate_and_normalize_url(
    raw_url: str,
    *,
    allowed_domains: Iterable[str] = (),
    blocked_domains: Iterable[str] = (),
    allow_http: bool = False,
    allow_unrestricted_domains: bool = False,
) -> str:
    """Validate a URL against all browser security boundaries and return normalized URL."""
    ok, reason = is_url_allowed(
        raw_url,
        allowed_domains=allowed_domains,
        blocked_domains=blocked_domains,
        allow_http=allow_http,
        allow_unrestricted_domains=allow_unrestricted_domains,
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


_AUTH_OAUTH_HOST_LABELS = frozenset(
    {"accounts", "account", "auth", "login", "signin", "oauth", "oauth2", "sso", "identity"}
)
_AUTH_OAUTH_PATH_SEGMENTS = frozenset(
    {"login", "signin", "sign-in", "log-in", "oauth", "oauth2", "authorize", "consent", "sso"}
)
_FINANCIAL_HOST_LABELS = frozenset(
    {
        "bank",
        "banking",
        "netbanking",
        "checkout",
        "pay",
        "payments",
        "billing",
        "wallet",
        "paypal",
        "stripe",
        "razorpay",
    }
)
_FINANCIAL_PATH_SEGMENTS = frozenset(
    {
        "checkout",
        "payment",
        "payments",
        "billing",
        "netbanking",
        "banking",
        "upi",
        "fund-transfer",
        "wire-transfer",
    }
)


def classify_sensitive_url(raw_url: str) -> tuple[bool, str, str]:
    """Detect auth/OAuth (Item 49) and banking/checkout (Item 50) URLs by host label or path."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return False, "", ""
    try:
        parsed = urlsplit(raw_url.strip())
    except ValueError:
        return False, "", ""

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    host_labels = {lbl for lbl in hostname.split(".") if lbl}
    path_segments = {seg.strip().lower() for seg in (parsed.path or "").split("/") if seg.strip()}

    if (host_labels & _FINANCIAL_HOST_LABELS) or (path_segments & _FINANCIAL_PATH_SEGMENTS):
        return (
            True,
            "financial_checkout",
            f"URL '{raw_url.strip()}' targets a banking, payment, or checkout flow "
            "and requires explicit user approval.",
        )

    if (host_labels & _AUTH_OAUTH_HOST_LABELS) or (path_segments & _AUTH_OAUTH_PATH_SEGMENTS):
        return (
            True,
            "auth_oauth",
            f"URL '{raw_url.strip()}' targets a sign-in or OAuth consent flow "
            "and requires explicit user approval.",
        )

    return False, "", ""
