"""Unit tests for Section 7 tools and MainWindow runner/nudge wiring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from aura.proactive.nudges import FollowUpTracker
from aura.proactive.runner import ProactiveSection7Runner
from aura.proactive.triggers import EventTriggerKind, EventTriggerSpec
from aura.tools.proactive import create_section7_proactive_tools
from aura.ui.main_window import MainWindow


class _DummyBridge:
    def __init__(self) -> None:
        self.application = SimpleNamespace(settings=SimpleNamespace())

    def submit(self, fn, on_done=None, on_error=None):  # noqa: ANN001, ANN201
        return SimpleNamespace(cancel=lambda: None, done=lambda: True)


def _tool_name(tool: Any) -> str:
    meta = tool.metadata() if callable(tool.metadata) else tool.metadata
    return str(meta.name)


def _input_cls(tool: Any) -> type[Any]:
    model = tool.input_model
    if isinstance(model, type):
        return model
    if callable(model):
        return model
    return type(model)


@pytest.mark.asyncio
async def test_section7_tools_compile_dispatch_and_track_nudges(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 8, 30, tzinfo=UTC)
    tracker = FollowUpTracker(tmp_path / "nudges.db", clock=lambda: now)
    runner = ProactiveSection7Runner(follow_up_tracker=tracker)

    tools = {_tool_name(t): t for t in create_section7_proactive_tools(runner, tracker)}
    assert set(tools.keys()) == {
        "compile_yaml_workflow",
        "dispatch_section7_event",
        "ingest_follow_up_commitments",
        "list_follow_up_nudges",
    }

    compile_tool = tools["compile_yaml_workflow"]
    compile_out = await compile_tool.execute(
        _input_cls(compile_tool)(
            yaml_text="""
id: wf-brief
name: Morning Brief
tool_actions:
  - id: send_brief
    tool: notify_user
""",
            register_workflow=True,
        )
    )
    assert compile_out.allowed is True
    assert compile_out.data["workflow_id"] == "wf-brief"
    assert compile_out.data["registered"] is True

    runner.register_trigger(
        EventTriggerSpec(
            trigger_id="trig-brief",
            kind=EventTriggerKind.SCHEDULE_CRON,
            cron="30 8 * * 1-5",
            workflow_id="wf-brief",
        )
    )

    dispatch_tool = tools["dispatch_section7_event"]
    dispatch_out = await dispatch_tool.execute(
        _input_cls(dispatch_tool)(event_type="cron_tick", timestamp=now.isoformat())
    )
    assert dispatch_out.allowed is True
    assert "trig-brief" in dispatch_out.data["matched_triggers"]

    ingest_tool = tools["ingest_follow_up_commitments"]
    ingest_out = await ingest_tool.execute(
        _input_cls(ingest_tool)(
            text="I'll send the report by tomorrow.",
            source="chat",
        )
    )
    assert ingest_out.allowed is True
    assert len(ingest_out.data["commitments"]) == 1

    tracker.add_commitment(
        text="Submit final notes",
        due_at=now + timedelta(hours=1),
        source="note",
    )
    nudge_tool = tools["list_follow_up_nudges"]
    nudge_out = await nudge_tool.execute(_input_cls(nudge_tool)(lead_hours=4))
    assert nudge_out.allowed is True
    assert len(nudge_out.data["nudges"]) >= 1


@pytest.mark.asyncio
async def test_mainwindow_section7_runner_and_nudge_bridge(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    now = datetime(2026, 12, 15, 8, 30, tzinfo=UTC)
    tracker = FollowUpTracker(tmp_path / "ui_nudges.db", clock=lambda: now)
    runner = ProactiveSection7Runner(follow_up_tracker=tracker)

    win = MainWindow(_DummyBridge())  # type: ignore[arg-type]
    try:
        win.attach_section7_runner(runner, tracker)
        created = win.ingest_follow_up_commitments(
            "I'll send the report by tomorrow.", source="chat"
        )
        assert len(created) == 1

        tracker.add_commitment(
            text="Check deployment logs",
            due_at=now + timedelta(minutes=30),
            source="note",
        )
        nudges = win.collect_follow_up_nudges(lead_hours=2)
        assert len(nudges) >= 1
    finally:
        win.close()
