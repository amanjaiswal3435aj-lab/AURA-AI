"""Unit tests for Section 3 Pass 1 self-healing tools (Items 21-25)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.self_healing import (
    BatterySample,
    NetworkLlmSample,
    ThermalSample,
    create_self_healing_pass1_tools,
)


class FakeSelfHealingBackend:
    def __init__(self, *, battery_pct: float = 15.0, plugged: bool = False) -> None:
        self.battery_pct = battery_pct
        self.plugged = plugged
        self.tweaks_called: list[tuple[int, str]] = []

    def read_thermals(self) -> tuple[ThermalSample, ...]:
        return (ThermalSample(sensor_name="cpu_pkg", temperature_c=54.0),)

    def read_battery(self) -> BatterySample:
        return BatterySample(percent=self.battery_pct, power_plugged=self.plugged, secs_left=1800)

    def probe_network_and_ollama(
        self,
        *,
        ollama_host: str,
        ollama_port: int,
        probe_host: str,
        probe_port: int,
    ) -> NetworkLlmSample:
        _ = (ollama_host, ollama_port, probe_host, probe_port)
        return NetworkLlmSample(
            internet_reachable=False,
            ollama_reachable=True,
            ollama_models=("qwen2.5:3b",),
            offline_ready=True,
            detail="Offline detected; local Ollama fallback is active and ready.",
        )

    def apply_low_battery_power_tweaks(
        self,
        *,
        target_brightness: int,
        plan_query: str,
    ) -> list[str]:
        self.tweaks_called.append((target_brightness, plan_query))
        return [f"Plan -> {plan_query}", f"Brightness -> {target_brightness}%"]


@pytest.mark.asyncio
async def test_thermals_logs_network_cache_and_battery_tools(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    big_log = log_dir / "aura.log"
    big_log.write_text("ERROR test log entry\n" * 100, encoding="utf-8")

    cache_dir = tmp_path / "proj" / "__pycache__"
    cache_dir.mkdir(parents=True)
    (cache_dir / "mod.cpython-312.pyc").write_bytes(b"00" * 512)

    backend = FakeSelfHealingBackend(battery_pct=14.0, plugged=False)
    tools = {
        t.metadata.name: t
        for t in create_self_healing_pass1_tools(
            approved_directories=(tmp_path,),
            default_log_dir=log_dir,
            backend=backend,
        )
    }
    assert len(tools) == 5

    # Item 21: Thermals & workload
    th = await tools["check_system_thermals_and_workload"].execute(
        tools["check_system_thermals_and_workload"].input_model()
    )
    assert th.thermal_high_c == 54.0 and len(th.top_memory_processes) >= 1

    # Item 22: Log rotation & compression
    rot = await tools["rotate_and_compress_logs"].execute(
        tools["rotate_and_compress_logs"].input_model(
            directory=str(log_dir),
            max_file_kb=1,
        )
    )
    assert rot.archive_path is not None and Path(rot.archive_path).exists()
    assert not big_log.exists()
    with zipfile.ZipFile(rot.archive_path, "r") as zf:
        assert "aura.log" in zf.namelist()

    # Item 23: Network & local LLM fallback
    net = await tools["check_network_and_llm_fallback"].execute(
        tools["check_network_and_llm_fallback"].input_model()
    )
    assert net.internet_reachable is False and net.offline_ready is True

    # Item 24: Low-disk / forced safe cache cleanup
    cln = await tools["clean_temp_and_stale_caches"].execute(
        tools["clean_temp_and_stale_caches"].input_model(
            directory=str(tmp_path / "proj"),
            force_even_if_above_threshold=True,
            dry_run=False,
        )
    )
    assert cln.threshold_triggered is True and not cache_dir.exists()

    # Item 25: Battery <20% unplugged power-saving tweaks
    bat = await tools["check_battery_and_power_saver"].execute(
        tools["check_battery_and_power_saver"].input_model(low_battery_threshold=20.0)
    )
    assert bat.low_battery_unplugged is True and len(bat.tweaks_applied) == 2
    assert backend.tweaks_called == [(30, "Power Saver")]

    # Policy tiers
    policy = PolicyEngine(PolicyConfig(approved_directories=(tmp_path,)))
    assert (
        policy.evaluate(tools["check_system_thermals_and_workload"].metadata, {}).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        policy.evaluate(tools["check_network_and_llm_fallback"].metadata, {}).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        policy.evaluate(
            tools["rotate_and_compress_logs"].metadata, {"directory": str(log_dir)}
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
