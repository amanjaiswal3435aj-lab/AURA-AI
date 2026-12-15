"""Unit tests for Section 9 desktop runner bootstrap and clean transport teardown."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

from PySide6.QtCore import QObject, Signal

from aura.core.bootstrap import Section8EcosystemBundle, bootstrap_mainwindow_section8
from aura.core.config import Settings
from aura.ui import runner

_IDLE_STDIO_MCP = """
import json
import sys

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    res = {"tools": []} if req.get("method") == "tools/list" else {"ok": True}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": res}) + "\\n")
    sys.stdout.flush()
"""


def test_run_desktop_app_bootstraps_section8_and_closes_transports_on_exit(
    tmp_path: Path,
) -> None:
    mcp_script = tmp_path / "idle_mcp.py"
    mcp_script.write_text(_IDLE_STDIO_MCP.strip() + "\n", encoding="utf-8")

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="testing",
        data_dir=tmp_path,
        mcp_stdio_servers_json=json.dumps(
            [{"name": "runner-mcp", "command": [sys.executable, "-u", str(mcp_script)]}]
        ),
        telegram_allowed_senders="777",
    )

    captured: dict[str, Any] = {}
    close_calls = 0

    def _spy_bootstrap(
        window: Any, cfg: Settings | None = None, **kwargs: Any
    ) -> Section8EcosystemBundle:
        nonlocal close_calls
        bundle = bootstrap_mainwindow_section8(window, cfg, **kwargs)
        orig_close_all = bundle.mcp_registry.close_all

        async def _wrapped_close_all() -> None:
            nonlocal close_calls
            close_calls += 1
            await orig_close_all()

        bundle.mcp_registry.close_all = _wrapped_close_all  # type: ignore[method-assign]
        captured["bundle"] = bundle
        captured["window"] = window
        return bundle

    with patch.object(runner, "bootstrap_mainwindow_section8", side_effect=_spy_bootstrap):
        exit_code = runner.run_desktop_app(
            settings=settings,
            enable_tray=False,
            require_login=False,
            auto_close_ms=150,
            shutdown_timeout_seconds=10.0,
        )

    assert exit_code == 0
    assert "bundle" in captured
    bundle: Section8EcosystemBundle = captured["bundle"]
    assert bundle.mcp_registry.server_names() == ["runner-mcp"]
    assert close_calls == 1


def test_run_desktop_app_allows_minimal_window_without_section8_hook(tmp_path: Path) -> None:
    class _MinimalWindow(QObject):
        quit_requested = Signal()

        def __init__(self, bridge: Any, *, enable_tray: bool = True) -> None:
            super().__init__()
            self.bridge = bridge
            self.enable_tray = enable_tray
            self.forced_quit = False

        def initialize_state(self) -> None:
            return

        def show(self) -> None:
            return

        def close(self) -> None:
            self.quit_requested.emit()

        def force_quit(self) -> None:
            self.forced_quit = True

    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)  # type: ignore[call-arg]
    with patch.object(runner, "MainWindow", _MinimalWindow):
        exit_code = runner.run_desktop_app(
            settings=settings,
            enable_tray=False,
            require_login=False,
            auto_close_ms=50,
            shutdown_timeout_seconds=10.0,
        )

    assert exit_code == 0
