"""Unit tests for Section 7 productivity tools (Items 61-70)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aura.tools.productivity import create_productivity_tools


@pytest.mark.asyncio
async def test_section7_productivity_tools(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.md").write_text("# Today's coding notes\n", encoding="utf-8")

    tools = {
        t.metadata.name: t
        for t in create_productivity_tools(
            approved_directories=(workspace,),
            data_dir=tmp_path / "data",
        )
    }
    assert len(tools) == 8

    # Item 62: Focus Mode start -> status -> stop
    fm = tools["manage_focus_mode"]
    started = await fm.execute(
        fm.input_model(action="start", session_label="API Sprint", duration_minutes=30)
    )
    assert started.active is True and started.notifications_silenced is True

    # Item 61: Daily briefing reflects active Focus Mode + system summary
    brief = await tools["compile_daily_briefing"].execute(
        tools["compile_daily_briefing"].input_model()
    )
    assert brief.focus_mode_active is True
    assert "Daily Briefing" in brief.markdown_briefing

    # Item 70: Quiet mode state detects Focus Mode, call processes, and presentation windows
    qm = tools["evaluate_quiet_mode_state"]
    q_res = await qm.execute(
        qm.input_model(
            observed_processes=("Zoom.exe",),
            observed_window_titles=("PowerPoint Slide Show - Deck",),
        )
    )
    assert q_res.should_silence_non_urgent is True
    assert "focus_mode_active" in q_res.detected_activities
    assert "process:zoom.exe" in q_res.detected_activities

    stopped = await fm.execute(fm.input_model(action="stop"))
    assert stopped.active is False

    # Item 64: Screen time wellness threshold & break reset
    st = tools["track_screen_time_wellness"]
    nudge = await st.execute(
        st.input_model(
            action="heartbeat",
            max_continuous_minutes=50,
            simulated_elapsed_minutes=55.0,
        )
    )
    assert nudge.nudge_due is True
    ack = await st.execute(st.input_model(action="acknowledge_break"))
    assert ack.nudge_due is False and ack.breaks_taken_today == 1

    # Item 65: Searchable clipboard history with secret redaction
    cb = tools["manage_clipboard_history"]
    rec1 = await cb.execute(
        cb.input_model(action="record", text="https://docs.python.org/3/library/asyncio.html")
    )
    assert rec1.entries[0].kind == "url" and rec1.entries[0].redacted is False

    rec2 = await cb.execute(
        cb.input_model(action="record", text="api_key=sk-1234567890abcdef123456")
    )
    assert rec2.entries[0].redacted is True
    assert "[REDACTED_SECRET]" in rec2.entries[0].preview

    found = await cb.execute(cb.input_model(action="search", query="asyncio"))
    assert len(found.entries) == 1

    # Item 66: Multi-app routines (save -> list -> dry_run execute)
    rt = tools["manage_app_routines"]
    await rt.execute(
        rt.input_model(
            action="save_routine",
            routine_name="work_mode",
            apps=("code", "wt"),
            urls=("https://github.com",),
            enable_focus_mode=True,
        )
    )
    ran = await rt.execute(
        rt.input_model(action="run_routine", routine_name="work_mode", dry_run=True)
    )
    assert ran.routines[0].apps == ("code", "wt")

    # Item 68: Context-triggered reminders
    cr = tools["manage_context_reminders"]
    added = await cr.execute(
        cr.input_model(
            action="add",
            message="Test local API endpoint",
            trigger_type="process_running",
            trigger_pattern="wt.exe",
        )
    )
    assert added.total_active == 1
    ev = await cr.execute(
        cr.input_model(action="evaluate_context", observed_processes=("explorer.exe", "wt.exe"))
    )
    assert len(ev.matched_reminders) == 1
    assert ev.total_active == 0

    # Item 67: Strictly local end-of-day recap
    recap = await tools["compile_end_of_day_recap"].execute(
        tools["compile_end_of_day_recap"].input_model(hours_lookback=24)
    )
    assert recap.modified_files_count >= 1
    assert recap.focus_sessions_completed == 1
    assert Path(recap.recap_markdown_path).exists()
