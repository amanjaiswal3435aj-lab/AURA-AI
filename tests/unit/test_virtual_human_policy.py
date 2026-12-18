"""Unit tests for Milestone 3 autonomous tiered policy and open-app/web guardrails."""

from __future__ import annotations

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.browser.url_security import is_url_allowed
from aura.core.config import Settings
from aura.tools.contracts import ToolCategory, ToolMetadata, ToolRiskLevel
from aura.tools.windows_apps import _AppBoundaryGuard


def _meta(
    name: str,
    *,
    category: ToolCategory,
    risk: ToolRiskLevel,
    side_effects: bool = True,
) -> ToolMetadata:
    return ToolMetadata(
        name=name,
        description=f"Test tool {name}",
        category=category,
        risk_level=risk,
        side_effects=side_effects,
    )


def test_default_policy_keeps_side_effect_tools_approval_gated() -> None:
    policy = PolicyEngine(PolicyConfig(allowed_applications=frozenset({"notepad.exe"})))
    decision = policy.evaluate(
        _meta(
            "launch_application",
            category=ToolCategory.SYSTEM,
            risk=ToolRiskLevel.SYSTEM_ACTION,
        ),
        {"app_name": "notepad.exe"},
    )
    assert decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL


def test_autonomous_policy_allows_reversible_desktop_and_browser_actions() -> None:
    policy = PolicyEngine(
        PolicyConfig(
            autonomous_execution=True,
            allow_desktop_input=True,
            allow_unrestricted_applications=True,
            allow_unrestricted_browser_domains=True,
        )
    )

    launch_dec = policy.evaluate(
        _meta(
            "launch_application",
            category=ToolCategory.SYSTEM,
            risk=ToolRiskLevel.SYSTEM_ACTION,
        ),
        {"app_name": "spotify.exe"},
    )
    assert launch_dec.decision is PolicyDecisionKind.ALLOW

    key_dec = policy.evaluate(
        _meta(
            "send_keyboard_shortcut",
            category=ToolCategory.SYSTEM,
            risk=ToolRiskLevel.SYSTEM_ACTION,
        ),
        {"keys": ["ctrl", "l"]},
    )
    assert key_dec.decision is PolicyDecisionKind.ALLOW

    nav_dec = policy.evaluate(
        _meta(
            "browser_navigate",
            category=ToolCategory.WEB,
            risk=ToolRiskLevel.EXTERNAL_NETWORK,
        ),
        {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    )
    assert nav_dec.decision is PolicyDecisionKind.ALLOW

    interact_dec = policy.evaluate(
        _meta(
            "browser_interact",
            category=ToolCategory.WEB,
            risk=ToolRiskLevel.EXTERNAL_NETWORK,
        ),
        {"action": "click", "element_index": 2},
    )
    assert interact_dec.decision is PolicyDecisionKind.ALLOW


def test_autonomous_policy_still_protects_destructive_sensitive_and_os_targets() -> None:
    policy = PolicyEngine(
        PolicyConfig(
            autonomous_execution=True,
            allow_desktop_input=True,
            allow_clipboard_read=True,
            allow_destructive_with_approval=True,
            allow_unrestricted_applications=True,
            allow_unrestricted_browser_domains=True,
            browser_blocked_domains=frozenset({"evil.example"}),
        )
    )

    # Protected OS process is ALWAYS denied
    prot_dec = policy.evaluate(
        _meta(
            "close_application",
            category=ToolCategory.SYSTEM,
            risk=ToolRiskLevel.SYSTEM_ACTION,
        ),
        {"app_name": "lsass.exe"},
    )
    assert prot_dec.decision is PolicyDecisionKind.DENY

    # Force-closing an app still requires approval
    force_dec = policy.evaluate(
        _meta(
            "close_application",
            category=ToolCategory.SYSTEM,
            risk=ToolRiskLevel.SYSTEM_ACTION,
        ),
        {"app_name": "notepad.exe", "force": True, "pid": 1234, "create_time": 12345.6},
    )
    assert force_dec.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    # Destructive actions still require approval
    dest_dec = policy.evaluate(
        _meta(
            "delete_path_permanently",
            category=ToolCategory.SYSTEM,
            risk=ToolRiskLevel.DESTRUCTIVE,
        ),
        {},
    )
    assert dest_dec.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    # External communications & arbitrary shell commands still require approval
    mail_dec = policy.evaluate(
        _meta("send_email", category=ToolCategory.WEB, risk=ToolRiskLevel.EXTERNAL_NETWORK),
        {},
    )
    assert mail_dec.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    shell_dec = policy.evaluate(
        _meta(
            "run_validated_command",
            category=ToolCategory.SYSTEM,
            risk=ToolRiskLevel.SYSTEM_ACTION,
        ),
        {},
    )
    assert shell_dec.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    # Sensitive URLs still require approval, blocked domains still denied
    login_dec = policy.evaluate(
        _meta(
            "browser_navigate",
            category=ToolCategory.WEB,
            risk=ToolRiskLevel.EXTERNAL_NETWORK,
        ),
        {"url": "https://accounts.example.com/login"},
    )
    assert login_dec.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    blocked_dec = policy.evaluate(
        _meta(
            "browser_navigate",
            category=ToolCategory.WEB,
            risk=ToolRiskLevel.EXTERNAL_NETWORK,
        ),
        {"url": "https://evil.example/page"},
    )
    assert blocked_dec.decision is PolicyDecisionKind.DENY

    # Typing into password selector is denied even in autonomous mode
    pw_dec = policy.evaluate(
        _meta(
            "browser_interact",
            category=ToolCategory.WEB,
            risk=ToolRiskLevel.EXTERNAL_NETWORK,
        ),
        {"action": "type", "selector": "input[name=password]", "text": "secret"},
    )
    assert pw_dec.decision is PolicyDecisionKind.DENY


def test_unrestricted_url_and_app_guards_keep_hard_security_blocks() -> None:
    ok_pub, _ = is_url_allowed("https://example.org/docs", allow_unrestricted_domains=True)
    assert ok_pub is True

    ok_local, _ = is_url_allowed("https://127.0.0.1/admin", allow_unrestricted_domains=True)
    assert ok_local is False

    ok_http, _ = is_url_allowed("http://example.org", allow_unrestricted_domains=True)
    assert ok_http is False

    guard = _AppBoundaryGuard(allow_unrestricted_applications=True)
    assert guard.is_allowed("notepad.exe") is True
    assert guard.is_allowed("lsass.exe") is False
    assert guard.is_executable_allowed(r"C:\Windows\System32\notepad.exe") is True
    assert guard.is_executable_allowed(r"C:\Windows\System32\lsass.exe") is False


def test_settings_wires_milestone3_flags_with_safe_defaults() -> None:
    default_settings = Settings(_env_file=None)
    assert default_settings.to_policy_config().autonomous_execution is False
    assert default_settings.to_policy_config().allow_unrestricted_applications is False
    assert default_settings.to_browser_config().allow_unrestricted_domains is False

    auto_settings = Settings(
        _env_file=None,
        agent_autonomous_execution=True,
        agent_allow_unrestricted_applications=True,
        browser_allow_unrestricted_domains=True,
    )
    pol = auto_settings.to_policy_config()
    browser = auto_settings.to_browser_config()
    assert pol.autonomous_execution is True
    assert pol.allow_unrestricted_applications is True
    assert pol.allow_unrestricted_browser_domains is True
    assert browser.allow_unrestricted_domains is True
