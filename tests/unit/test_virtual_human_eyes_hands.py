"""Unit tests for Milestone 1 universal browser and Windows UIA eyes & hands."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aura.browser.backend import PlaywrightBrowserBackend
from aura.browser.contracts import BrowserConfig, PageSnapshot
from aura.browser.session_manager import BrowserSessionManager
from aura.tools.browser_automation import (
    BrowserInspectPageInput,
    BrowserInteractInput,
    create_browser_tools,
)
from aura.tools.contracts import ToolRiskLevel
from aura.tools.exceptions import ToolExecutionError
from aura.tools.windows_apps import (
    InspectWindowUIInput,
    Win32ApplicationBackend,
    WindowInfo,
    create_windows_app_tools,
)


class _FakeLocator:
    def __init__(self, log: list[tuple[str, Any]], label: str) -> None:
        self._log = log
        self._label = label

    @property
    def first(self) -> _FakeLocator:
        return self

    async def click(self) -> None:
        self._log.append(("click", self._label))

    async def dblclick(self) -> None:
        self._log.append(("dblclick", self._label))

    async def fill(self, value: str) -> None:
        self._log.append(("fill", (self._label, value)))

    async def inner_text(self) -> str:
        return "Sample body text"


class _FakeKeyboard:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self._log = log

    async def type(self, value: str) -> None:
        self._log.append(("keyboard.type", value))

    async def press(self, key: str) -> None:
        self._log.append(("keyboard.press", key))


class _FakeMouse:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self._log = log

    async def wheel(self, dx: int, dy: int) -> None:
        self._log.append(("mouse.wheel", (dx, dy)))


class _FakePlaywrightPage:
    def __init__(self) -> None:
        self.url = "https://example.com/app"
        self.log: list[tuple[str, Any]] = []
        self.keyboard = _FakeKeyboard(self.log)
        self.mouse = _FakeMouse(self.log)

    async def title(self) -> str:
        return "Example Interactive App"

    async def inner_text(self, selector: str) -> str:
        del selector
        return "Loaded page content"

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self.log, selector)

    def get_by_text(self, text: str, *, exact: bool = False) -> _FakeLocator:
        del exact
        return _FakeLocator(self.log, f"text={text}")

    async def evaluate(self, script: str, arg: Any) -> dict[str, Any]:
        del script, arg
        return {
            "total_found": 2,
            "elements": [
                {
                    "index": 1,
                    "tag": "input",
                    "role": "searchbox",
                    "label": "Search",
                    "selector": '[data-aura-idx="1"]',
                    "value_preview": "",
                    "href": "",
                    "disabled": False,
                },
                {
                    "index": 2,
                    "tag": "button",
                    "role": "button",
                    "label": "Play",
                    "selector": '[data-aura-idx="2"]',
                    "value_preview": "",
                    "href": "",
                    "disabled": False,
                },
            ],
        }

    async def wait_for_timeout(self, ms: int) -> None:
        self.log.append(("wait", ms))

    async def go_back(self, wait_until: str = "domcontentloaded") -> None:
        self.log.append(("back", wait_until))


@pytest.mark.asyncio
async def test_playwright_backend_inspect_and_interact_actions() -> None:
    backend = PlaywrightBrowserBackend(BrowserConfig())
    fake_page = _FakePlaywrightPage()
    backend._running = True
    backend._context = object()
    backend._pages = {"tab-1": fake_page}
    backend._active_tab_id = "tab-1"

    inspected = await backend.inspect_page_elements(max_elements=10)
    assert inspected["tab_id"] == "tab-1"
    assert inspected["total_found"] == 2
    assert inspected["elements"][0]["selector"] == '[data-aura-idx="1"]'

    snap = await backend.interact_page(
        action="type",
        element_index=1,
        text="lofi beats",
        submit=True,
        wait_ms=0,
    )
    assert isinstance(snap, PageSnapshot)
    assert ("click", '[data-aura-idx="1"]') in fake_page.log
    assert ("fill", ('[data-aura-idx="1"]', "lofi beats")) in fake_page.log
    assert ("keyboard.press", "Enter") in fake_page.log

    await backend.interact_page(action="press_key", key="Space", wait_ms=0)
    assert ("keyboard.press", "Space") in fake_page.log

    await backend.interact_page(action="scroll", scroll_y=450, wait_ms=0)
    assert ("mouse.wheel", (0, 450)) in fake_page.log


@pytest.mark.asyncio
async def test_browser_tools_register_inspect_and_block_sensitive_type(tmp_path: Path) -> None:
    backend = PlaywrightBrowserBackend(BrowserConfig())
    fake_page = _FakePlaywrightPage()
    backend._running = True
    backend._context = object()
    backend._pages = {"tab-1": fake_page}
    backend._active_tab_id = "tab-1"

    manager = BrowserSessionManager(config=BrowserConfig(), backend=backend)
    await manager.start()
    try:
        tools = {
            t.metadata.name: t
            for t in create_browser_tools(manager, approved_directories=(tmp_path,))
        }
        assert "browser_inspect_page" in tools
        assert "browser_interact" in tools
        assert tools["browser_inspect_page"].metadata.risk_level is ToolRiskLevel.READ_ONLY

        inspect_out = await tools["browser_inspect_page"].execute(BrowserInspectPageInput())
        assert len(inspect_out.elements) == 2

        with pytest.raises(ToolExecutionError, match="Sensitive credential or payment selector"):
            await tools["browser_interact"].execute(
                BrowserInteractInput(action="type", selector="input[name=password]", text="secret")
            )
    finally:
        await manager.stop()


class _FakeWindowsEyesBackend:
    def discover_installed_apps(self, *, query: str | None, limit: int):
        del query, limit
        return (), 0

    def resolve_executable(self, app_name: str):
        del app_name
        return None

    def launch_application(self, executable_path: str, arguments: tuple[str, ...]) -> int:
        del executable_path, arguments
        return 1234

    def list_windows(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
        limit: int,
    ) -> tuple[WindowInfo, ...]:
        del app_name, title_contains, limit
        return (
            WindowInfo(
                hwnd=4242,
                pid=999,
                process_name="msedge.exe",
                title="Browser Window",
                is_visible=True,
                is_minimized=False,
                is_maximized=False,
                left=0,
                top=0,
                width=1280,
                height=720,
            ),
        )

    def activate_window(self, hwnd: int) -> WindowInfo:
        return self.list_windows(app_name=None, title_contains=None, limit=1)[0]

    def manage_window(self, hwnd: int, action: Any, *, x, y, width, height) -> WindowInfo:
        del hwnd, action, x, y, width, height
        return self.list_windows(app_name=None, title_contains=None, limit=1)[0]

    def close_application(self, app_name: str, *, force: bool, timeout_seconds: float, **kwargs):
        del app_name, force, timeout_seconds, kwargs
        return ()

    def inspect_window_ui(self, hwnd: int, *, max_controls: int = 40):
        assert hwnd == 4242
        return (
            "uia",
            (
                {
                    "index": 1,
                    "name": "Address and search bar",
                    "control_type": "Edit",
                    "automation_id": "view_1022",
                    "enabled": True,
                    "offscreen": False,
                    "rect": (10, 10, 400, 40),
                    "value_preview": "https://example.com",
                },
            ),
            1,
        )

    def interact_ui_control(self, hwnd: int, *, control_name: str, action: Any, text: str | None):
        del hwnd, control_name, action, text
        return True, None


@pytest.mark.asyncio
async def test_inspect_window_ui_tool_registered_and_returns_controls() -> None:
    tools = {
        t.metadata.name: t
        for t in create_windows_app_tools(backend=_FakeWindowsEyesBackend())
    }
    assert "inspect_window_ui" in tools
    tool = tools["inspect_window_ui"]
    assert tool.metadata.risk_level is ToolRiskLevel.READ_ONLY

    out = await tool.execute(InspectWindowUIInput(app_name="msedge.exe", max_controls=20))
    assert out.hwnd == 4242
    assert out.backend_mode == "uia"
    assert len(out.controls) == 1
    assert out.controls[0].name == "Address and search bar"
    assert out.controls[0].control_type == "Edit"


def test_win32_backend_prefers_uia_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = Win32ApplicationBackend()
    monkeypatch.setattr(backend, "_ensure_windows", lambda: None)
    monkeypatch.setattr(
        backend,
        "_interact_ui_control_uia",
        lambda hwnd, *, control_name, action, text: (True, f"uia:{control_name}:{action}"),
    )
    ok, observed = backend.interact_ui_control(
        101,
        control_name="Play",
        action="click",
        text=None,
    )
    assert ok is True
    assert observed == "uia:Play:click"
    assert isinstance(datetime.now(UTC), datetime)
