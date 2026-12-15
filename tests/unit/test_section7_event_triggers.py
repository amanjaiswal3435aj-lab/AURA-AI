"""Unit tests for Section 7 event-driven triggers (cron, filesystem, clipboard/hotkey)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from aura.proactive.triggers import (
    EventTriggerKind,
    EventTriggerSpec,
    evaluate_event_trigger,
    matches_cron,
)


def test_cron_weekday_morning_briefing_match() -> None:
    # Tuesday 2026-12-15 08:30 UTC -> weekday() == 1 -> cron dow == 2 (Mon-Fri is 1-5)
    tue_morning = datetime(2026, 12, 15, 8, 30, tzinfo=UTC)
    sun_morning = datetime(2026, 12, 13, 8, 30, tzinfo=UTC)

    assert matches_cron("30 8 * * 1-5", tue_morning) is True
    assert matches_cron("30 8 * * 1-5", sun_morning) is False

    spec = EventTriggerSpec(
        trigger_id="trig-morning",
        kind=EventTriggerKind.SCHEDULE_CRON,
        cron="30 8 * * 1-5",
        workflow_id="wf-morning-briefing",
    )
    res = evaluate_event_trigger(spec, {"timestamp": tue_morning})
    assert res.matched is True
    assert res.workflow_id == "wf-morning-briefing"
    assert res.payload["slot"] == "2026-12-15T08:30"


def test_filesystem_drop_trigger_for_toread_and_finance(tmp_path: Path) -> None:
    toread = tmp_path / "Documents" / "ToRead"
    finance = tmp_path / "Finance"
    toread.mkdir(parents=True)
    finance.mkdir(parents=True)

    pdf_file = toread / "paper.pdf"
    pdf_file.write_text("pdf bytes", encoding="utf-8")
    txt_file = toread / "notes.txt"
    txt_file.write_text("notes", encoding="utf-8")
    invoice_csv = finance / "inv_dec.csv"
    invoice_csv.write_text("item,amount\n", encoding="utf-8")

    pdf_spec = EventTriggerSpec(
        trigger_id="trig-toread-pdf",
        kind=EventTriggerKind.FILESYSTEM_EVENT,
        watch_dir=str(toread),
        extensions=(".pdf",),
        workflow_id="wf-summarize-pdf",
    )
    inv_spec = EventTriggerSpec(
        trigger_id="trig-finance-invoice",
        kind=EventTriggerKind.FILESYSTEM_EVENT,
        watch_dir=str(finance),
        extensions=(".pdf", ".csv"),
        workflow_id="wf-parse-invoice",
    )

    assert evaluate_event_trigger(pdf_spec, {"file_path": str(pdf_file)}).matched is True
    assert evaluate_event_trigger(pdf_spec, {"file_path": str(txt_file)}).matched is False
    assert evaluate_event_trigger(pdf_spec, {"file_path": str(invoice_csv)}).matched is False
    assert evaluate_event_trigger(inv_spec, {"file_path": str(invoice_csv)}).matched is True


def test_clipboard_hotkey_trigger_for_rewrite_translate_fact_check() -> None:
    spec = EventTriggerSpec(
        trigger_id="trig-clip-hotkey",
        kind=EventTriggerKind.CLIPBOARD_HOTKEY,
        hotkey="Ctrl+Shift+A",
        workflow_id="wf-clipboard-transform",
    )

    res = evaluate_event_trigger(
        spec,
        {
            "text": "Draft paragraph to polish.",
            "hotkey": "ctrl+shift+a",
            "mode": "rewrite",
        },
    )
    assert res.matched is True
    assert res.payload["mode"] == "rewrite"

    empty_res = evaluate_event_trigger(spec, {"text": "   ", "hotkey": "Ctrl+Shift+A"})
    assert empty_res.matched is False
