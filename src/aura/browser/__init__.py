"""Isolated Playwright browser automation, URL security, and research workflows."""

from aura.browser.backend import BrowserBackend, PlaywrightBrowserBackend
from aura.browser.contracts import (
    DEFAULT_SEARCH_URL_TEMPLATE,
    UNTRUSTED_WEB_NOTICE,
    BrowserConfig,
    BrowserError,
    BrowserLifecycleError,
    BrowserSecurityError,
    BrowserTabInfo,
    BrowserUnavailableError,
    CitationRecord,
    DownloadReceipt,
    PageSnapshot,
    SearchResultItem,
    VerificationReport,
    normalize_domain_pattern,
)
from aura.browser.research import (
    build_citation,
    summarize_page_text,
    verify_research_result,
)
from aura.browser.session_manager import BrowserSessionManager
from aura.browser.untrusted import (
    compute_content_digest,
    detect_prompt_injection_signals,
    extract_visible_text_from_html,
    fence_untrusted_web_content,
    sanitize_untrusted_text,
)
from aura.browser.url_security import (
    extract_domain,
    host_matches_domain,
    is_sensitive_form_field,
    is_url_allowed,
    validate_and_normalize_url,
)

__all__ = [
    "BrowserBackend",
    "BrowserConfig",
    "BrowserError",
    "BrowserLifecycleError",
    "BrowserSecurityError",
    "BrowserSessionManager",
    "BrowserTabInfo",
    "BrowserUnavailableError",
    "CitationRecord",
    "DEFAULT_SEARCH_URL_TEMPLATE",
    "DownloadReceipt",
    "PageSnapshot",
    "PlaywrightBrowserBackend",
    "SearchResultItem",
    "UNTRUSTED_WEB_NOTICE",
    "VerificationReport",
    "build_citation",
    "compute_content_digest",
    "detect_prompt_injection_signals",
    "extract_domain",
    "extract_visible_text_from_html",
    "fence_untrusted_web_content",
    "host_matches_domain",
    "is_sensitive_form_field",
    "is_url_allowed",
    "normalize_domain_pattern",
    "sanitize_untrusted_text",
    "summarize_page_text",
    "validate_and_normalize_url",
    "verify_research_result",
]
