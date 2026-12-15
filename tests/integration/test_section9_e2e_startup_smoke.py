"""Integration smoke tests for headless startup, Section 8/9 bootstrap, and Windows spec."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from aura.core import application as app_module
from aura.core.bootstrap import Section8EcosystemBundle, bootstrap_mainwindow_section8
from aura.core.config import Settings
from aura.integrations.messaging_bridge import MessagingPlatform
from aura.routing.hybrid_router import RouteTarget
from aura.ui import runner

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SMOKE_STDIO_MCP = """
import json
import sys

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    res = {"tools": [{"name": "smoke_ping", "description": "Smoke ping"}]}
    if req.get("method") != "tools/list":
        res = {"ok": True}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": res}) + "\\n")
    sys.stdout.flush()
"""


def test_headless_application_startup_and_clean_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `aura.core.application.main([])` boots and tears down cleanly in headless mode."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="testing",
        data_dir=tmp_path,
        proactive_start_background_loop=False,
    )
    monkeypatch.setattr(app_module, "get_settings", lambda: settings)

    exit_code = app_module.main([])

    assert exit_code == 0
    assert tmp_path.exists()


def test_desktop_e2e_bootstrap_transports_and_clean_teardown(tmp_path: Path) -> None:
    """Verify full desktop startup, Section 8/9 bootstrap, vault sync, routing, and teardown."""
    vault_dir = tmp_path / "obsidian_vault"
    mcp_script = tmp_path / "smoke_mcp.py"
    mcp_script.write_text(_SMOKE_STDIO_MCP.strip() + "\n", encoding="utf-8")

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="testing",
        data_dir=tmp_path,
        proactive_start_background_loop=False,
        notes_vault_dir=vault_dir,
        mcp_stdio_servers_json=json.dumps(
            [{"name": "smoke-mcp", "command": [sys.executable, "-u", str(mcp_script)]}]
        ),
        telegram_bot_token="smoke-bot-token",
        telegram_allowed_senders="88",
    )

    state: dict[str, Any] = {"close_calls": 0}

    def _spy_bootstrap(
        window: Any,
        cfg: Settings | None = None,
        **kwargs: Any,
    ) -> Section8EcosystemBundle:
        bundle = bootstrap_mainwindow_section8(window, cfg, **kwargs)

        # Exercise router privacy/cloud decision and Markdown vault sync while attached
        bundle.notes_connector.push_note("smoke", "Smoke Note", "Section 9 E2E verified.\n")
        synced = window.sync_notes_vault(vault_dir)
        state["synced_slugs"] = [item.slug for item in synced]
        state["privacy_route"] = window.route_model_prompt(
            "Check my bank password safely",
            is_online=True,
        )
        state["complex_route"] = window.route_model_prompt(
            "Architect a distributed multi-file scheduler",
            is_online=True,
        )
        state["telegram_authorized"] = bundle.messaging_bridge.is_authorized(
            MessagingPlatform.TELEGRAM,
            "88",
        )
        state["mcp_servers"] = bundle.mcp_registry.server_names()

        orig_close_all = bundle.mcp_registry.close_all

        async def _tracked_close_all() -> None:
            state["close_calls"] += 1
            await orig_close_all()

        bundle.mcp_registry.close_all = _tracked_close_all  # type: ignore[method-assign]
        return bundle

    with patch.object(runner, "bootstrap_mainwindow_section8", side_effect=_spy_bootstrap):
        exit_code = runner.run_desktop_app(
            settings=settings,
            enable_tray=False,
            require_login=False,
            auto_close_ms=180,
            shutdown_timeout_seconds=10.0,
        )

    assert exit_code == 0
    assert state["synced_slugs"] == ["smoke"]
    assert (vault_dir / "smoke.md").is_file()
    assert state["privacy_route"].target == RouteTarget.LOCAL_OLLAMA
    assert state["complex_route"].target == RouteTarget.CLOUD
    assert state["telegram_authorized"] is True
    assert state["mcp_servers"] == ["smoke-mcp"]
    assert state["close_calls"] == 1


def test_windows_pyinstaller_spec_and_entry_script_valid() -> None:
    """Validate PyInstaller spec syntax, key bundle directives, and frozen launcher dispatch."""
    spec_path = _REPO_ROOT / "packaging" / "aura_ai.spec"
    entry_path = _REPO_ROOT / "packaging" / "desktop_entry.py"

    assert spec_path.is_file()
    assert entry_path.is_file()

    spec_src = spec_path.read_text(encoding="utf-8")
    ast.parse(spec_src, filename=str(spec_path))
    assert 'collect_submodules("aura")' in spec_src
    assert 'name="AURA-AI"' in spec_src
    assert "exclude_binaries=True" in spec_src
    assert "COLLECT(" in spec_src
    assert 'AURA_PKG_DIR / "storage" / "alembic"' in spec_src
    assert 'collect_submodules("alembic")' in spec_src

    spec = importlib.util.spec_from_file_location("aura_desktop_entry", entry_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with patch.object(app_module, "main", return_value=0) as mock_main:
        assert module.launch([]) == 0
        mock_main.assert_called_once_with(["--gui"])

    with patch.object(app_module, "main", return_value=0) as mock_main:
        assert module.launch(["--headless"]) == 0
        mock_main.assert_called_once_with([])
