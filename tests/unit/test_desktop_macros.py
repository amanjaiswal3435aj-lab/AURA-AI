"""Unit tests for desktop_macros: focused Unicode typing and verified multi-step UI macros."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.desktop_macros import (
    ForegroundWindowSnapshot,
    MacroStepSpec,
    MacroStepVerification,
    create_desktop_macro_tools,
)
from aura.tools.exceptions import ToolExecutionError


class FakeDesktopMacroBackend:
    def __init__(self) -> None:
        self.foreground = ForegroundWindowSnapshot(
            hwnd=101, process_name="notepad.exe", title="Untitled - Notepad"
        )
        self.typed_history: list[tuple[str, bool]] = []
        self.shortcuts: list[tuple[str, ...]] = []
        self.mouse_events: list[tuple[str, int, int]] = []

    def get_foreground_window(self) -> ForegroundWindowSnapshot:
        return self.foreground

    def type_unicode_text(self, text: str, *, press_enter: bool = False) -> int:
        self.typed_history.append((text, press_enter))
        return len(text)

    def send_shortcut(self, keys: tuple[str, ...]) -> None:
        self.shortcuts.append(keys)
        if keys == ("ctrl", "s"):
            self.foreground = ForegroundWindowSnapshot(
                hwnd=202, process_name="notepad.exe", title="Save As"
            )

    def mouse_action(self, *, action: str, x: int, y: int) -> None:
        self.mouse_events.append((action, x, y))

    def activate_window(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
    ) -> ForegroundWindowSnapshot:
        self.foreground = ForegroundWindowSnapshot(
            hwnd=303,
            process_name=(app_name or "notepad") + ".exe",
            title=title_contains or "Activated Window",
        )
        return self.foreground


@pytest.mark.asyncio
async def test_focused_typing_checks_protected_and_expected_window() -> None:
    backend = FakeDesktopMacroBackend()
    tools = {
        t.metadata.name: t
        for t in create_desktop_macro_tools(
            protected_processes=("explorer.exe", "csrss.exe"),
            backend=backend,
        )
    }

    out = await tools["type_into_focused_field"].execute(
        tools["type_into_focused_field"].input_model(
            text="Hello AURA!",
            press_enter=True,
            expected_app="notepad",
            expected_title_contains="Notepad",
        )
    )
    assert out.characters_typed == 11
    assert out.pressed_enter is True
    assert backend.typed_history == [("Hello AURA!", True)]

    # Wrong foreground window blocks typing
    with pytest.raises(ToolExecutionError, match="expected 'code'"):
        await tools["type_into_focused_field"].execute(
            tools["type_into_focused_field"].input_model(text="oops", expected_app="code")
        )

    # Protected foreground process blocks typing
    backend.foreground = ForegroundWindowSnapshot(
        hwnd=999, process_name="explorer.exe", title="Taskbar"
    )
    with pytest.raises(ToolExecutionError, match="protected"):
        await tools["type_into_focused_field"].execute(
            tools["type_into_focused_field"].input_model(text="blocked")
        )


@pytest.mark.asyncio
async def test_verified_ui_macro_succeeds_and_halts_on_mismatch() -> None:
    backend = FakeDesktopMacroBackend()
    tools = {
        t.metadata.name: t
        for t in create_desktop_macro_tools(
            protected_processes=("csrss.exe",),
            backend=backend,
        )
    }

    # Happy path: type -> Ctrl+S -> verify "Save As" dialog opened
    res = await tools["run_verified_ui_macro"].execute(
        tools["run_verified_ui_macro"].input_model(
            inter_step_delay_ms=0,
            steps=(
                MacroStepSpec(action="type_text", text="Draft notes"),
                MacroStepSpec(
                    action="shortcut",
                    keys=("ctrl", "s"),
                    verify=MacroStepVerification(
                        expect_process="notepad",
                        expect_title_contains="Save As",
                        expect_window_changed=True,
                        verify_timeout_ms=100,
                    ),
                ),
            ),
        )
    )
    assert res.halted_on_error is False
    assert res.completed_steps == 2
    assert res.reports[1].verified is True

    # Failure path: step 1 verification fails -> macro halts before step 2 executes
    res_fail = await tools["run_verified_ui_macro"].execute(
        tools["run_verified_ui_macro"].input_model(
            inter_step_delay_ms=0,
            steps=(
                MacroStepSpec(
                    action="click",
                    x=100,
                    y=200,
                    verify=MacroStepVerification(
                        expect_title_contains="Nonexistent Dialog",
                        verify_timeout_ms=60,
                    ),
                ),
                MacroStepSpec(action="type_text", text="must not run"),
            ),
        )
    )
    assert res_fail.halted_on_error is True
    assert res_fail.completed_steps == 0
    assert len(res_fail.reports) == 1
    assert len(backend.typed_history) == 1  # step 2 was never executed

    # Validation rejects click without coordinates
    with pytest.raises(ValidationError):
        MacroStepSpec(action="click")


def test_desktop_macros_respect_allow_desktop_input_policy() -> None:
    tools = {t.metadata.name: t for t in create_desktop_macro_tools()}

    # Default policy (allow_desktop_input=False) denies both tools
    strict_policy = PolicyEngine(PolicyConfig(allow_desktop_input=False))
    for name in ("type_into_focused_field", "run_verified_ui_macro"):
        assert strict_policy.evaluate(tools[name].metadata, {}).decision is PolicyDecisionKind.DENY

    # Enabled desktop input still requires explicit user approval
    enabled_policy = PolicyEngine(PolicyConfig(allow_desktop_input=True))
    for name in ("type_into_focused_field", "run_verified_ui_macro"):
        assert (
            enabled_policy.evaluate(tools[name].metadata, {}).decision
            is PolicyDecisionKind.REQUIRE_APPROVAL
        )
