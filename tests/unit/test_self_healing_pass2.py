"""Unit tests for Section 3 Pass 2 self-healing tools (Items 26-30)."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.dev_ops import CommandRunResult
from aura.tools.self_healing import (
    BatterySample,
    NetworkLlmSample,
    ThermalSample,
    create_self_healing_pass2_tools,
)


class FakeCmdBackend:
    def __init__(self) -> None:
        self.seen: list[tuple[str, ...]] = []

    def run_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_seconds: float,
    ) -> CommandRunResult:
        _ = (cwd, timeout_seconds)
        cmd = tuple(argv)
        self.seen.append(cmd)
        if len(self.seen) == 1:
            return CommandRunResult(cmd, str(cwd), 1, "", "transient fail", 5)
        return CommandRunResult(cmd, str(cwd), 0, "ok", "", 5)


class FakeHealBackend:
    def read_thermals(self) -> tuple[ThermalSample, ...]:
        return ()

    def read_battery(self) -> BatterySample:
        return BatterySample(percent=80.0, power_plugged=True, secs_left=None)

    def probe_network_and_ollama(
        self,
        *,
        ollama_host: str,
        ollama_port: int,
        probe_host: str,
        probe_port: int,
    ) -> NetworkLlmSample:
        _ = (ollama_host, ollama_port, probe_host, probe_port)
        return NetworkLlmSample(True, True, ("qwen2.5:3b",), True, "Ollama active.")

    def apply_low_battery_power_tweaks(
        self, *, target_brightness: int, plan_query: str
    ) -> list[str]:
        _ = (target_brightness, plan_query)
        return []


@pytest.mark.asyncio
async def test_retry_backup_sqlite_startup_and_submodule_tools(tmp_path: Path) -> None:
    cmd_b = FakeCmdBackend()
    heal_b = FakeHealBackend()
    tools = {
        t.metadata.name: t
        for t in create_self_healing_pass2_tools(
            approved_directories=(tmp_path,),
            protected_processes=("explorer.exe",),
            backend=heal_b,
        )
    }
    assert len(tools) == 5

    # Inject fake command backend into retry tool
    tools["run_with_retry_fallback"]._cmd_backend = cmd_b  # type: ignore[attr-defined]
    ret = await tools["run_with_retry_fallback"].execute(
        tools["run_with_retry_fallback"].input_model(
            command=("ruff", "check", "src"),
            directory=str(tmp_path),
            max_attempts=3,
            backoff_seconds=0.0,
        )
    )
    assert ret.succeeded is True and ret.attempts_made == 2 and ret.used_fallback is False

    # Item 27: Rolling backup + retention pruning
    src_dir = tmp_path / "workspace"
    src_dir.mkdir()
    (src_dir / "cfg.json").write_text('{"ok":true}', encoding="utf-8")
    bkp_dir = tmp_path / "backups"
    bkp = await tools["create_rolling_backup"].execute(
        tools["create_rolling_backup"].input_model(
            source_path=str(src_dir),
            backup_directory=str(bkp_dir),
            label="ws",
            keep_snapshots=2,
        )
    )
    assert bkp.files_backed_up == 1 and Path(bkp.backup_path).exists()

    # Item 28: SQLite integrity check + stale lock cleanup
    db_path = src_dir / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO t (val) VALUES ('alpha')")
    conn.commit()
    conn.close()
    stale_lock = src_dir / "state.db.lock"
    stale_lock.write_text("stale", encoding="utf-8")

    sq = await tools["verify_and_repair_sqlite_dbs"].execute(
        tools["verify_and_repair_sqlite_dbs"].input_model(
            directory=str(src_dir),
            clean_stale_locks=True,
            dry_run=False,
        )
    )
    assert sq.databases_checked == 1 and sq.healthy_count == 1
    assert str(stale_lock) in sq.results[0].cleaned_locks and not stale_lock.exists()

    # Item 29: Startup audit
    st = await tools["audit_startup_programs"].execute(
        tools["audit_startup_programs"].input_model()
    )
    assert st.non_system_count >= 0

    # Item 30: Sub-module status check
    sm = await tools["manage_sub_module_health"].execute(
        tools["manage_sub_module_health"].input_model(action="status")
    )
    assert sm.succeeded is True and sm.ollama_reachable is True

    # Policy tiers
    policy = PolicyEngine(PolicyConfig(approved_directories=(tmp_path,)))
    assert (
        policy.evaluate(tools["audit_startup_programs"].metadata, {}).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        policy.evaluate(
            tools["create_rolling_backup"].metadata,
            {"source_path": str(src_dir), "backup_directory": str(bkp_dir)},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
