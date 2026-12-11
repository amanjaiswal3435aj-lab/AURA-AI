"""Stage 2C (BUG-004 & REL-001) AST and runtime hygiene regression tests."""

from __future__ import annotations

import ast
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aura.proactive.contracts import ScheduleKind, ScheduleSpec
from aura.proactive.exceptions import ProactiveScheduleError
from aura.proactive.schedule import compute_next_run


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _src_python_files() -> list[Path]:
    root = _repo_root() / "src" / "aura"
    assert root.is_dir()
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def test_bug004_zero_runtime_assert_statements_in_src_aura() -> None:
    repo = _repo_root()
    violations: list[str] = []
    for py_file in _src_python_files():
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                rel = py_file.relative_to(repo).as_posix()
                violations.append(f"{rel}:{node.lineno}")
    assert violations == []


def test_rel001_zero_silent_except_pass_blocks_in_src_aura() -> None:
    repo = _repo_root()
    violations: list[str] = []
    for py_file in _src_python_files():
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ExceptHandler)
                and len(node.body) == 1
                and isinstance(node.body[0], ast.Pass)
            ):
                rel = py_file.relative_to(repo).as_posix()
                violations.append(f"{rel}:{node.lineno}")
    assert violations == []


def test_bug004_schedule_guard_raises_typed_error_instead_of_assertion_error() -> None:
    bad_spec = ScheduleSpec.model_construct(
        kind=ScheduleKind.INTERVAL,
        timezone="UTC",
        interval_seconds=None,
        run_at=None,
        time_of_day=None,
        weekdays=(),
        day_of_month=None,
        end_at=None,
        max_runs=None,
    )
    with pytest.raises(ProactiveScheduleError, match="interval_seconds"):
        compute_next_run(bad_spec, after=datetime.now(UTC))


def test_rel001_voice_com_cleanup_logs_error_instead_of_swallowing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from aura.voice import providers as voice_providers

    class _BadCom:
        def CoUninitialize(self) -> None:
            raise RuntimeError("com teardown error")

    with caplog.at_level(logging.DEBUG, logger="aura.voice.providers"):
        voice_providers._co_uninit(_BadCom())
    assert any("CoUninitialize" in rec.message for rec in caplog.records)
