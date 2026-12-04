"""Headless end-to-end tests for the PySide6 desktop launcher and --gui dispatch."""

import logging
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from aura.core.application import main as app_main
from aura.core.config import Settings
from aura.ui import run_desktop_app


def test_run_desktop_app_boots_runs_event_loop_and_exits_cleanly(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )
    logger = logging.getLogger("test.aura.ui.runner")

    exit_code = run_desktop_app(
        settings=settings,
        logger=logger,
        enable_tray=False,
        auto_close_ms=80,
    )

    assert exit_code == 0
    assert (tmp_path / "aura.db").exists()


def test_application_main_dispatches_gui_flag_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[bool] = []

    def fake_run_desktop_app() -> int:
        called.append(True)
        return 0

    import aura.ui.runner as runner_module

    monkeypatch.setattr(runner_module, "run_desktop_app", fake_run_desktop_app)

    assert app_main(["--gui"]) == 0
    assert called == [True]
