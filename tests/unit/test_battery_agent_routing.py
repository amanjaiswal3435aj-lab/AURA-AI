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
