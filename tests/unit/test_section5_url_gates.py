"""Unit tests for Section 5 Items 49-50: auth/OAuth and banking/checkout URL approval gates."""

from __future__ import annotations

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.browser.url_security import classify_sensitive_url
from aura.tools.contracts import ToolCategory, ToolMetadata, ToolRiskLevel


def test_classify_sensitive_url_precision() -> None:
    assert classify_sensitive_url("https://docs.python.org/3/library/json.html")[0] is False
    assert classify_sensitive_url("https://example.com/display/payload")[0] is False

    is_auth, auth_cat, _ = classify_sensitive_url("https://accounts.example.com/oauth2/authorize")
    assert is_auth is True and auth_cat == "auth_oauth"

    is_login, login_cat, _ = classify_sensitive_url("https://example.com/login")
    assert is_login is True and login_cat == "auth_oauth"

    is_fin, fin_cat, _ = classify_sensitive_url("https://checkout.example.com/order")
    assert is_fin is True and fin_cat == "financial_checkout"

    is_bank, bank_cat, _ = classify_sensitive_url("https://netbanking.example.com/home")
    assert is_bank is True and bank_cat == "financial_checkout"


def test_policy_forces_approval_on_auth_and_financial_urls() -> None:
    engine = PolicyEngine(
        PolicyConfig(
            browser_allowed_domains=("example.com",),
            auto_approve_max_risk=ToolRiskLevel.EXTERNAL_NETWORK,
        )
    )
    nav_meta = ToolMetadata(
        name="browser_navigate",
        description="Navigate to URL",
        category=ToolCategory.WEB,
        risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
        side_effects=False,
    )

    # Normal allowlisted page can auto-approve under relaxed config
    normal = engine.evaluate(nav_meta, {"url": "https://example.com/docs/payload"})
    assert normal.decision is PolicyDecisionKind.ALLOW

    # OAuth/login URL still forces REQUIRE_APPROVAL (Item 49)
    oauth = engine.evaluate(nav_meta, {"url": "https://accounts.example.com/oauth2/authorize"})
    assert oauth.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    # Banking/checkout URL still forces REQUIRE_APPROVAL (Item 50)
    checkout = engine.evaluate(nav_meta, {"url": "https://example.com/checkout"})
    assert checkout.decision is PolicyDecisionKind.REQUIRE_APPROVAL
