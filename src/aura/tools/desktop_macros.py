"""Desktop input and verified UI macros: Unicode typing and post-step verified macros."""

from __future__ import annotations

import asyncio
import ctypes
import struct
import time
from collections.abc import Iterable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

import psutil
from pydantic import Field, model_validator

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.desktop_ops import Win32DesktopBackend, normalize_shortcut_keys
from aura.tools.exceptions import ToolExecutionError
from aura.tools.workspace_ops import WindowsWorkspaceBackend

MacroActionKind = Literal[
    "shortcut",
    "type_text",
    "click",
    "double_click",
    "right_click",
    "move",
    "wait",
    "activate_window",
]

_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_VK_TAB = 0x09
_VK_RETURN = 0x0D
_SW_RESTORE = 9

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


@dataclass(frozen=True)
class ForegroundWindowSnapshot:
    hwnd: int
    process_name: str
    title: str


@runtime_checkable
class DesktopMacroBackend(Protocol):
    """Injectable backend for focused Unicode typing, UI actions, and foreground state checks."""

    def get_foreground_window(self) -> ForegroundWindowSnapshot: ...
    def type_unicode_text(self, text: str, *, press_enter: bool = False) -> int: ...
    def send_shortcut(self, keys: tuple[str, ...]) -> None: ...
    def mouse_action(
        self,
        *,
        action: Literal["move", "left_click", "right_click", "double_click"],
        x: int,
        y: int,
    ) -> None: ...
    def activate_window(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
    ) -> ForegroundWindowSnapshot: ...


class WindowsDesktopMacroBackend:
    """Native Win32 backend using Unicode SendInput and foreground window inspection."""

    def __init__(self) -> None:
        self._desktop = Win32DesktopBackend()
        self._workspace = WindowsWorkspaceBackend()
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT

    def get_foreground_window(self) -> ForegroundWindowSnapshot:
        hwnd = int(self._user32.GetForegroundWindow())
        if not hwnd:
            return ForegroundWindowSnapshot(hwnd=0, process_name="", title="")
        length = int(self._user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            self._user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
            title = buf.value.strip()
        pid = wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        proc_name = ""
        if pid.value > 4:
            try:
                proc_name = psutil.Process(pid.value).name()
            except psutil.NoSuchProcess, psutil.AccessDenied:
                proc_name = ""
        return ForegroundWindowSnapshot(hwnd=hwnd, process_name=proc_name, title=title)

    def _send_inputs(self, inputs: list[_INPUT]) -> None:
        if not inputs:
            return
        array = (_INPUT * len(inputs))(*inputs)
        sent = int(self._user32.SendInput(len(inputs), ctypes.byref(array), ctypes.sizeof(_INPUT)))
        if sent != len(inputs):
            raise ToolExecutionError(
                f"Windows SendInput accepted {sent}/{len(inputs)} keyboard events."
            )

    def type_unicode_text(self, text: str, *, press_enter: bool = False) -> int:
        inputs: list[_INPUT] = []
        chars_sent = 0
        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                inputs.append(
                    _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=_VK_RETURN)))
                )
                inputs.append(
                    _INPUT(
                        type=_INPUT_KEYBOARD,
                        union=_INPUT_UNION(
                            ki=_KEYBDINPUT(wVk=_VK_RETURN, dwFlags=_KEYEVENTF_KEYUP)
                        ),
                    )
                )
                chars_sent += 1
                continue
            if ch == "\t":
                inputs.append(
                    _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=_VK_TAB)))
                )
                inputs.append(
                    _INPUT(
                        type=_INPUT_KEYBOARD,
                        union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=_VK_TAB, dwFlags=_KEYEVENTF_KEYUP)),
                    )
                )
                chars_sent += 1
                continue
            raw_u16 = ch.encode("utf-16-le")
            units = struct.unpack(f"<{len(raw_u16) // 2}H", raw_u16)
            for unit in units:
                inputs.append(
                    _INPUT(
                        type=_INPUT_KEYBOARD,
                        union=_INPUT_UNION(
                            ki=_KEYBDINPUT(wVk=0, wScan=unit, dwFlags=_KEYEVENTF_UNICODE)
                        ),
                    )
                )
                inputs.append(
                    _INPUT(
                        type=_INPUT_KEYBOARD,
                        union=_INPUT_UNION(
                            ki=_KEYBDINPUT(
                                wVk=0,
                                wScan=unit,
                                dwFlags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP,
                            )
                        ),
                    )
                )
            chars_sent += 1

        if press_enter:
            inputs.append(
                _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=_VK_RETURN)))
            )
            inputs.append(
                _INPUT(
                    type=_INPUT_KEYBOARD,
                    union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=_VK_RETURN, dwFlags=_KEYEVENTF_KEYUP)),
                )
            )

        # Send in bounded chunks to avoid saturating the OS input queue on long dictations
        chunk_size = 128
        for i in range(0, len(inputs), chunk_size):
            self._send_inputs(inputs[i : i + chunk_size])
            if i + chunk_size < len(inputs):
                time.sleep(0.01)
        return chars_sent

    def send_shortcut(self, keys: tuple[str, ...]) -> None:
        self._desktop.send_keyboard_shortcut(keys)

    def mouse_action(
        self,
        *,
        action: Literal["move", "left_click", "right_click", "double_click"],
        x: int,
        y: int,
    ) -> None:
        self._desktop.perform_mouse_action(action=action, x=x, y=y, scroll_delta=0)

    def activate_window(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
    ) -> ForegroundWindowSnapshot:
        windows = self._workspace.list_open_windows(include_minimized=True)
        norm_app = app_name.strip().lower().removesuffix(".exe") if app_name else None
        norm_title = title_contains.strip().lower() if title_contains else None

        target = None
        for win in windows:
            stem = win.process_name.lower().removesuffix(".exe")
            if norm_app and norm_app != stem and norm_app not in win.process_name.lower():
                continue
            if norm_title and norm_title not in win.title.lower():
                continue
            target = win
            break

        if target is None:
            raise ToolExecutionError(
                f"No open window matched app_name={app_name!r}, title_contains={title_contains!r}."
            )

        if target.state == "minimized":
            self._user32.ShowWindow(wintypes.HWND(target.hwnd), _SW_RESTORE)
        self._user32.SetForegroundWindow(wintypes.HWND(target.hwnd))
        time.sleep(0.1)
        return self.get_foreground_window()


def _is_process_protected(process_name: str, protected: frozenset[str]) -> bool:
    if not process_name:
        return False
    low = process_name.lower()
    stem = low.removesuffix(".exe")
    return low in protected or stem in protected


def _matches_process(actual: str, expected: str) -> bool:
    a = actual.strip().lower().removesuffix(".exe")
    e = expected.strip().lower().removesuffix(".exe")
    return bool(a and e and (a == e or e in actual.lower()))


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class TypeIntoFocusedFieldInput(StrictToolModel):
    """Type dictated or specified text directly into the currently focused desktop input field."""

    text: str = Field(min_length=1, max_length=4000)
    press_enter: bool = False
    expected_app: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Optional foreground process name check before typing (e.g., 'notepad').",
    )
    expected_title_contains: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Optional substring that must appear in the active window title before typing.",
    )


class TypeIntoFocusedFieldOutput(StrictToolModel):
    """Verified outcome of typing text into the focused field."""

    characters_typed: int = Field(ge=0)
    pressed_enter: bool
    target_process: str
    target_window_title: str


class MacroStepVerification(StrictToolModel):
    """Post-step state assertion evaluated after executing a desktop macro step."""

    expect_process: str | None = Field(default=None, min_length=1, max_length=120)
    expect_title_contains: str | None = Field(default=None, min_length=1, max_length=200)
    expect_window_changed: bool = False
    verify_timeout_ms: int = Field(default=1000, ge=50, le=5000)


class MacroStepSpec(StrictToolModel):
    """One ordered action inside a verified desktop UI macro."""

    action: MacroActionKind
    keys: tuple[str, ...] = ()
    text: str | None = Field(default=None, max_length=2000)
    press_enter: bool = False
    x: int | None = Field(default=None, ge=-32768, le=32768)
    y: int | None = Field(default=None, ge=-32768, le=32768)
    wait_ms: int | None = Field(default=None, ge=50, le=5000)
    app_name: str | None = Field(default=None, min_length=1, max_length=120)
    title_contains: str | None = Field(default=None, min_length=1, max_length=200)
    verify: MacroStepVerification | None = None

    @model_validator(mode="after")
    def validate_action_fields(self) -> MacroStepSpec:
        if self.action == "shortcut":
            if not self.keys:
                raise ValueError("action='shortcut' requires non-empty 'keys'.")
            normalize_shortcut_keys(self.keys)
        elif self.action == "type_text":
            if not self.text:
                raise ValueError("action='type_text' requires non-empty 'text'.")
        elif self.action in ("click", "double_click", "right_click", "move"):
            if self.x is None or self.y is None:
                raise ValueError(f"action='{self.action}' requires both 'x' and 'y' coordinates.")
        elif self.action == "wait":
            if self.wait_ms is None:
                raise ValueError("action='wait' requires 'wait_ms'.")
        elif self.action == "activate_window":
            if not self.app_name and not self.title_contains:
                raise ValueError(
                    "action='activate_window' requires 'app_name' or 'title_contains'."
                )
        return self


class RunVerifiedUIMacroInput(StrictToolModel):
    """Execute a multi-step desktop UI macro with post-step state verification."""

    steps: tuple[MacroStepSpec, ...] = Field(min_length=1, max_length=15)
    inter_step_delay_ms: int = Field(default=120, ge=0, le=2000)
    stop_on_verification_failure: bool = True


class MacroStepReport(StrictToolModel):
    """Verification report for one executed macro step."""

    step_index: int = Field(ge=1)
    action: MacroActionKind
    succeeded: bool
    verified: bool
    observed_process: str
    observed_title: str
    detail: str


class RunVerifiedUIMacroOutput(StrictToolModel):
    """Summary of a multi-step verified desktop UI macro run."""

    completed_steps: int = Field(ge=0)
    total_steps: int = Field(ge=1)
    halted_on_error: bool
    reports: tuple[MacroStepReport, ...]


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class TypeIntoFocusedFieldTool(BaseTool[TypeIntoFocusedFieldInput, TypeIntoFocusedFieldOutput]):
    """Type or dictate Unicode text directly into the currently focused desktop input field."""

    def __init__(
        self,
        backend: DesktopMacroBackend,
        protected_processes: Iterable[str],
    ) -> None:
        self._backend = backend
        self._protected = frozenset(p.lower() for p in protected_processes)
        self._metadata = ToolMetadata(
            name="type_into_focused_field",
            description=(
                "Type or dictate text directly into the currently focused input field in any "
                "non-protected desktop app, with optional foreground window verification."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[TypeIntoFocusedFieldInput]:
        return TypeIntoFocusedFieldInput

    @property
    def output_model(self) -> type[TypeIntoFocusedFieldOutput]:
        return TypeIntoFocusedFieldOutput

    def _run_sync(self, params: TypeIntoFocusedFieldInput) -> TypeIntoFocusedFieldOutput:
        fg = self._backend.get_foreground_window()
        if _is_process_protected(fg.process_name, self._protected):
            raise ToolExecutionError(
                f"Refusing to type into protected foreground process '{fg.process_name}'."
            )
        if params.expected_app and not _matches_process(fg.process_name, params.expected_app):
            raise ToolExecutionError(
                f"Focused window process is '{fg.process_name}', expected '{params.expected_app}'."
            )
        if (
            params.expected_title_contains
            and params.expected_title_contains.lower() not in fg.title.lower()
        ):
            raise ToolExecutionError(
                f"Focused window title '{fg.title}' does not contain "
                f"'{params.expected_title_contains}'."
            )
        typed = self._backend.type_unicode_text(params.text, press_enter=params.press_enter)
        after = self._backend.get_foreground_window()
        return TypeIntoFocusedFieldOutput(
            characters_typed=typed,
            pressed_enter=params.press_enter,
            target_process=after.process_name or fg.process_name,
            target_window_title=after.title or fg.title,
        )

    async def execute(self, params: TypeIntoFocusedFieldInput) -> TypeIntoFocusedFieldOutput:
        return await asyncio.to_thread(self._run_sync, params)


class RunVerifiedUIMacroTool(BaseTool[RunVerifiedUIMacroInput, RunVerifiedUIMacroOutput]):
    """Execute ordered desktop UI macro steps with post-step foreground state verification."""

    def __init__(
        self,
        backend: DesktopMacroBackend,
        protected_processes: Iterable[str],
    ) -> None:
        self._backend = backend
        self._protected = frozenset(p.lower() for p in protected_processes)
        self._metadata = ToolMetadata(
            name="run_verified_ui_macro",
            description=(
                "Execute a multi-step desktop UI macro (hotkeys, clicks, Unicode typing, wait, "
                "activate_window) with post-step window/process verification to prevent errors."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=60.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RunVerifiedUIMacroInput]:
        return RunVerifiedUIMacroInput

    @property
    def output_model(self) -> type[RunVerifiedUIMacroOutput]:
        return RunVerifiedUIMacroOutput

    def _verify_step(
        self,
        before: ForegroundWindowSnapshot,
        verify: MacroStepVerification,
    ) -> tuple[bool, ForegroundWindowSnapshot, str]:
        deadline = time.monotonic() + (verify.verify_timeout_ms / 1000.0)
        last_snap = self._backend.get_foreground_window()
        while True:
            last_snap = self._backend.get_foreground_window()
            reasons: list[str] = []
            if verify.expect_process and not _matches_process(
                last_snap.process_name, verify.expect_process
            ):
                reasons.append(
                    f"expected process '{verify.expect_process}', got '{last_snap.process_name}'"
                )
            if (
                verify.expect_title_contains
                and verify.expect_title_contains.lower() not in last_snap.title.lower()
            ):
                reasons.append(
                    f"expected title containing '{verify.expect_title_contains}', "
                    f"got '{last_snap.title}'"
                )
            if verify.expect_window_changed and (
                last_snap.hwnd == before.hwnd and last_snap.title == before.title
            ):
                reasons.append("foreground window did not change")

            if not reasons:
                return True, last_snap, "Post-step verification passed."
            if time.monotonic() >= deadline:
                return False, last_snap, "; ".join(reasons)
            time.sleep(0.05)

    def _run_sync(self, params: RunVerifiedUIMacroInput) -> RunVerifiedUIMacroOutput:
        reports: list[MacroStepReport] = []
        halted = False
        mouse_map: dict[str, Literal["move", "left_click", "right_click", "double_click"]] = {
            "move": "move",
            "click": "left_click",
            "right_click": "right_click",
            "double_click": "double_click",
        }

        for idx, step in enumerate(params.steps, start=1):
            before = self._backend.get_foreground_window()
            if step.action not in ("wait", "activate_window") and _is_process_protected(
                before.process_name, self._protected
            ):
                reports.append(
                    MacroStepReport(
                        step_index=idx,
                        action=step.action,
                        succeeded=False,
                        verified=False,
                        observed_process=before.process_name,
                        observed_title=before.title,
                        detail=(
                            f"Blocked input into protected foreground process "
                            f"'{before.process_name}'."
                        ),
                    )
                )
                halted = True
                break

            try:
                if step.action == "shortcut":
                    norm_keys = normalize_shortcut_keys(step.keys)
                    self._backend.send_shortcut(norm_keys)
                    detail = f"Sent shortcut {'+'.join(norm_keys)}."
                elif step.action == "type_text":
                    if not (step.text is not None):
                        raise ToolExecutionError("Invariant failed: step.text is not None")
                    count = self._backend.type_unicode_text(step.text, press_enter=step.press_enter)
                    detail = f"Typed {count} character(s)."
                elif step.action in mouse_map:
                    if not (step.x is not None and step.y is not None):
                        raise ToolExecutionError(
                            "Invariant failed: step.x is not None and step.y is not None"
                        )
                    self._backend.mouse_action(
                        action=mouse_map[step.action],
                        x=step.x,
                        y=step.y,
                    )
                    detail = f"Executed {step.action} at ({step.x}, {step.y})."
                elif step.action == "wait":
                    if not (step.wait_ms is not None):
                        raise ToolExecutionError("Invariant failed: step.wait_ms is not None")
                    time.sleep(step.wait_ms / 1000.0)
                    detail = f"Waited {step.wait_ms} ms."
                elif step.action == "activate_window":
                    if step.app_name and _is_process_protected(step.app_name, self._protected):
                        raise ToolExecutionError(
                            f"Target application '{step.app_name}' is protected by policy."
                        )
                    self._backend.activate_window(
                        app_name=step.app_name,
                        title_contains=step.title_contains,
                    )
                    detail = "Activated target window."
                else:
                    raise ToolExecutionError(f"Unsupported macro action: {step.action}")
            except ToolExecutionError as exc:
                after_err = self._backend.get_foreground_window()
                reports.append(
                    MacroStepReport(
                        step_index=idx,
                        action=step.action,
                        succeeded=False,
                        verified=False,
                        observed_process=after_err.process_name,
                        observed_title=after_err.title,
                        detail=str(exc),
                    )
                )
                halted = True
                break

            if step.verify is not None:
                ok, observed, v_detail = self._verify_step(before, step.verify)
                reports.append(
                    MacroStepReport(
                        step_index=idx,
                        action=step.action,
                        succeeded=ok,
                        verified=ok,
                        observed_process=observed.process_name,
                        observed_title=observed.title,
                        detail=f"{detail} {v_detail}",
                    )
                )
                if not ok and params.stop_on_verification_failure:
                    halted = True
                    break
            else:
                observed = self._backend.get_foreground_window()
                reports.append(
                    MacroStepReport(
                        step_index=idx,
                        action=step.action,
                        succeeded=True,
                        verified=True,
                        observed_process=observed.process_name,
                        observed_title=observed.title,
                        detail=detail,
                    )
                )

            if idx < len(params.steps) and params.inter_step_delay_ms > 0:
                time.sleep(params.inter_step_delay_ms / 1000.0)

        completed = sum(1 for r in reports if r.succeeded)
        return RunVerifiedUIMacroOutput(
            completed_steps=completed,
            total_steps=len(params.steps),
            halted_on_error=halted,
            reports=tuple(reports),
        )

    async def execute(self, params: RunVerifiedUIMacroInput) -> RunVerifiedUIMacroOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_desktop_macro_tools(
    *,
    protected_processes: Iterable[str] = (),
    backend: DesktopMacroBackend | None = None,
) -> tuple[Tool, ...]:
    """Create focused-field typing and verified desktop UI macro tools."""
    active_backend = backend or WindowsDesktopMacroBackend()
    return (
        TypeIntoFocusedFieldTool(active_backend, protected_processes),
        RunVerifiedUIMacroTool(active_backend, protected_processes),
    )
