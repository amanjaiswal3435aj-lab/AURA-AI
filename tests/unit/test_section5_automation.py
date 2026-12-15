"""Unit tests for Section 5: Deep OS, Desktop & Developer Automation (Windows)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aura.automation import (
    AlertSeverity,
    ClipboardHistoryManager,
    ClipboardTransformMode,
    DeveloperGitCopilot,
    FileOperationKind,
    PowerPlanMode,
    ProcessSample,
    SandboxedCodeRunner,
    SmartFileOrganizer,
    SystemHealthGuard,
    SystemMetricsSnapshot,
    WindowsOsController,
    WindowTileLayout,
)


def test_smart_file_organizer_rename_dedupe_sort_csv_and_pdf(tmp_path: Path) -> None:
    organizer = SmartFileOrganizer([tmp_path])

    # 1. Natural rename
    rename_dir = tmp_path / "docs"
    rename_dir.mkdir()
    (rename_dir / "Draft Report.txt").write_text("hello", encoding="utf-8")
    (rename_dir / "Draft Notes.txt").write_text("world", encoding="utf-8")

    plan = organizer.plan_natural_rename(
        rename_dir,
        "replace Draft with Final snake_case number sequentially",
        glob_pattern="*.txt",
    )
    assert len(plan) == 2
    assert all(a.kind == FileOperationKind.RENAME for a in plan)
    organizer.apply_plan(plan, dry_run=False)
    assert (rename_dir / "001_final_notes.txt").exists()
    assert (rename_dir / "002_final_report.txt").exists()

    # 2. Deduplication
    dedupe_dir = tmp_path / "dupes"
    dedupe_dir.mkdir()
    (dedupe_dir / "a.bin").write_bytes(b"identical-bytes")
    (dedupe_dir / "b.bin").write_bytes(b"identical-bytes")
    (dedupe_dir / "c.bin").write_bytes(b"unique-bytes")

    dedupe_plan = organizer.plan_deduplication(dedupe_dir)
    assert len(dedupe_plan) == 1
    assert dedupe_plan[0].source.name == "b.bin"
    organizer.apply_plan(dedupe_plan, dry_run=False)
    assert (dedupe_dir / "a.bin").exists()
    assert not (dedupe_dir / "b.bin").exists()

    # 3. Downloads sort
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    (downloads / "photo.png").write_bytes(b"img")
    (downloads / "setup.msi").write_bytes(b"msi")
    (downloads / "budget.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    sort_plan = organizer.plan_downloads_sort(downloads)
    organizer.apply_plan(sort_plan, dry_run=False)
    assert (downloads / "Images" / "photo.png").exists()
    assert (downloads / "Installers" / "setup.msi").exists()
    assert (downloads / "Spreadsheets" / "budget.csv").exists()

    # 4. CSV cleaning
    raw_csv = tmp_path / "raw.csv"
    clean_csv = tmp_path / "clean.csv"
    raw_csv.write_text(
        " User Name , Email \n"
        " Alice , alice@example.com \n"
        " , \n"
        " Alice , alice@example.com \n"
        " Bob , \n",
        encoding="utf-8",
    )
    report = organizer.clean_csv(raw_csv, clean_csv, fill_empty="N/A")
    assert report.headers == ["user_name", "email"]
    assert report.removed_blank_rows == 1
    assert report.removed_duplicate_rows == 1
    assert report.output_rows == 2
    assert "Bob,N/A" in clean_csv.read_text(encoding="utf-8")

    # 5. PDF merge & split hooks + root enforcement
    pdf1 = tmp_path / "one.pdf"
    pdf2 = tmp_path / "two.pdf"
    pdf1.write_bytes(b"%PDF-1")
    pdf2.write_bytes(b"%PDF-2")
    merged = tmp_path / "merged.pdf"
    pages = organizer.merge_pdfs(
        [pdf1, pdf2],
        merged,
        merger=lambda srcs, dst: (
            dst.write_bytes(b"".join(s.read_bytes() for s in srcs)),
            len(srcs),
        )[1],
    )
    assert pages == 2
    assert merged.exists()

    split_out = organizer.split_pdf(
        merged,
        tmp_path / "pages",
        splitter=lambda src, out_dir: [out_dir / f"{src.stem}_1.pdf"],
    )
    assert len(split_out) == 1

    with pytest.raises(PermissionError):
        organizer.plan_downloads_sort(tmp_path.parent)


def test_windows_os_controller_and_clipboard_manager() -> None:
    executed_cmds: list[list[str]] = []
    controller = WindowsOsController(
        command_runner=lambda cmd: (executed_cmds.append(cmd), "ok")[1],
        dry_run_default=True,
    )

    preview = controller.set_dark_mode(True)
    assert preview.executed is False
    assert "AppsUseLightTheme -Value 0" in preview.command[-1]

    wifi_res = controller.set_wireless_state("wifi", False, dry_run=False)
    assert wifi_res.executed is True
    assert wifi_res.risk_tier == "Ask First"
    assert len(executed_cmds) == 1

    tile_res = controller.tile_window("Visual Studio Code", WindowTileLayout.LEFT, dry_run=False)
    assert tile_res.executed is True

    power_res = controller.set_power_plan(PowerPlanMode.POWER_SAVER, dry_run=False)
    assert power_res.command[:2] == ["powercfg", "/setactive"]

    dnd_res = controller.set_do_not_disturb(True)
    assert "ToastEnabled -Value 0" in dnd_res.command[-1]

    audio_res = controller.set_audio_output("Headphones")
    assert "Headphones" in audio_res.command[-1]

    with pytest.raises(ValueError, match="disallowed shell"):
        controller.launch_app("notepad.exe; calc.exe")

    # Clipboard history + transforms
    clip = ClipboardHistoryManager(
        max_items=2,
        translator=lambda txt, lang: f"[{lang}] {txt}",
    )
    e1 = clip.record('{"b":1,"a":2}')
    clip.pin(e1.entry_id, pinned=True)
    e2 = clip.record("Reach out to team@example.com or visit https://aura.local/docs today.")
    clip.record("Third item evicts unpinned second item.")

    remaining_ids = [e.entry_id for e in clip.list_entries()]
    assert e1.entry_id in remaining_ids
    assert e2.entry_id not in remaining_ids

    formatted = clip.transform(e1.entry_id, ClipboardTransformMode.FORMAT_JSON)
    assert formatted.startswith('{\n  "a": 2,')

    emails = clip.transform(
        "Mail a@b.com and c@d.org and a@b.com",
        ClipboardTransformMode.EXTRACT_EMAILS,
    )
    assert emails == "a@b.com\nc@d.org"

    urls = clip.transform(
        "Docs at https://example.com/a and http://localhost:8000/api",
        ClipboardTransformMode.EXTRACT_URLS,
    )
    assert "https://example.com/a" in urls
    assert "http://localhost:8000/api" in urls

    summary = clip.transform(
        "First sentence. Second sentence. Third sentence.",
        ClipboardTransformMode.SUMMARIZE,
    )
    assert "First sentence. Second sentence." in summary
    assert "(6 words)" in summary

    translated = clip.transform(
        "Hello world",
        ClipboardTransformMode.TRANSLATE,
        target_language="Hindi",
    )
    assert translated == "[Hindi] Hello world"


def test_developer_git_copilot_and_sandbox_runner(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "engine.py").write_text(
        "def compute_score(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignored.py").write_text("compute_score\n", encoding="utf-8")

    copilot = DeveloperGitCopilot(
        tmp_path,
        command_runner=lambda _cmd, _cwd: (
            1,
            "FAILED tests/unit/test_engine.py::test_zero\n1 failed, 14 passed, 1 skipped in 0.4s",
            "",
        ),
    )

    hits = copilot.search_code("compute_score", extensions=[".py"])
    assert len(hits) == 1
    assert hits[0].path.as_posix() == "src/engine.py"
    assert hits[0].line_number == 1

    diff_text = (
        "diff --git a/src/engine.py b/src/engine.py\n"
        "--- a/src/engine.py\n"
        "+++ b/src/engine.py\n"
        "+def fix_zero_division(x: int) -> int:\n"
        "+    return x if x else 1\n"
        "-    return x * 2\n"
    )
    summary = copilot.summarize_diff(diff_text)
    assert summary.files_changed == ["src/engine.py"]
    assert summary.additions == 2
    assert summary.deletions == 1
    assert "fix_zero_division" in summary.symbols_added

    commit_msg = copilot.suggest_commit_message(diff_text)
    assert commit_msg == "fix(src): update engine"

    test_res = copilot.run_tests("tests/unit")
    assert test_res.passed == 14
    assert test_res.failed == 1
    assert test_res.skipped == 1
    assert test_res.failed_tests == ["tests/unit/test_engine.py::test_zero"]

    tb = (
        "Traceback (most recent call last):\n"
        '  File "src/engine.py", line 12, in compute\n'
        '    return data["missing"]\n'
        "KeyError: 'missing'\n"
    )
    diag = copilot.diagnose_traceback(tb)
    assert diag.error_type == "KeyError"
    assert diag.source_file == "src/engine.py"
    assert diag.line_number == 12
    assert diag.hints

    # Sandboxed Python execution + chart capture + destructive guard
    chart_dir = tmp_path / "charts"
    runner = SandboxedCodeRunner(timeout_sec=5.0, chart_output_dir=chart_dir)
    result = runner.run(
        "import os, pathlib\n"
        "print('sandbox-ok')\n"
        "out = pathlib.Path(os.environ['AURA_CHART_DIR']) / 'plot.svg'\n"
        "out.write_text('<svg></svg>', encoding='utf-8')\n"
    )
    assert result.exit_code == 0
    assert result.timed_out is False
    assert "sandbox-ok" in result.stdout
    assert len(result.chart_files) == 1
    assert result.chart_files[0].name == "plot.svg"

    with pytest.raises(PermissionError, match="Blocked"):
        runner.run("import shutil; shutil.rmtree('C:/')")


def test_system_health_guard_alerts_and_safe_cleanup(tmp_path: Path) -> None:
    temp_cache = tmp_path / "temp_cache"
    temp_cache.mkdir()
    junk_file = temp_cache / "stale.tmp"
    junk_file.write_bytes(b"x" * 4096)

    guard = SystemHealthGuard()
    snap = SystemMetricsSnapshot(
        cpu_percent=92.0,
        ram_percent=89.0,
        disk_used_percent=91.0,
        disk_free_gb=8.5,
        battery_percent=14.0,
        power_plugged=False,
        processes=(
            ProcessSample(pid=4242, name="runaway.exe", cpu_percent=78.0, memory_mb=2400.0),
        ),
    )

    report = guard.evaluate(snap, temp_dirs=[temp_cache])
    codes = {alert.code for alert in report.alerts}
    assert {"HIGH_CPU", "HIGH_RAM", "LOW_DISK", "LOW_BATTERY", "RUNAWAY_PROCESS"} <= codes
    assert any(a.severity == AlertSeverity.WARNING for a in report.alerts)

    clean_sugg = next(s for s in report.suggestions if s.action_id == "clean_temp_caches")
    dry_res = guard.execute_safe_cleanup(clean_sugg, allowed_roots=[tmp_path], dry_run=True)
    assert dry_res["files_matched"] == 1
    assert dry_res["executed"] == 0
    assert junk_file.exists()

    exec_res = guard.execute_safe_cleanup(clean_sugg, allowed_roots=[tmp_path], dry_run=False)
    assert exec_res["files_matched"] == 1
    assert exec_res["executed"] == 1
    assert not junk_file.exists()
