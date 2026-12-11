"""Regression test for natural-language battery status routing in AgentEngine."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from aura.agent.engine import AgentTaskStatus
from aura.core.application import Application
from aura.core.config import Settings


@pytest.mark.asyncio
async def test_battery_percentage_prompt_executes_get_battery_status(
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.battery.routing"))
    await app.start()
    try:
        res = await app.agent_engine.run("what is battery percentage")
        assert res.status is AgentTaskStatus.COMPLETED
        assert res.tool_calls_used >= 1
        invoked = [
            tr
            for step in res.steps
            for tr in step.tool_results
            if tr.tool_name == "get_battery_status"
        ]
        assert invoked, "Expected 'get_battery_status' to be invoked."
        assert isinstance(invoked[0].output, dict) and "percent" in invoked[0].output
        assert "battery" in res.final_response.lower()
    finally:
        await app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "expected_tool"),
    [
        ("show system information", "get_system_info"),
        ("check disk usage", "get_disk_usage"),
        ("show network status", "get_network_status"),
        ("check knowledge base status", "knowledge_status"),
        ("search my knowledge base for architecture", "knowledge_search"),
        ("list my reminders and scheduled tasks", "proactive_list_tasks"),
        ("show my unread notifications", "proactive_list_notifications"),
    ],
)
async def test_bug003_deterministic_planner_routes_high_frequency_tools(
    tmp_path: Path,
    prompt: str,
    expected_tool: str,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.planner.routing"))
    await app.start()
    try:
        res = await app.agent_engine.run(prompt)
        assert res.status is AgentTaskStatus.COMPLETED
        invoked = [
            tr.tool_name
            for step in res.steps
            for tr in step.tool_results
            if tr.tool_name == expected_tool
        ]
        assert invoked, f"Expected '{expected_tool}' for prompt {prompt!r}"
    finally:
        await app.shutdown()
