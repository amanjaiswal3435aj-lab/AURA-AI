"""Unit tests for deterministic website-opening routing in planner.py."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from aura.agent.planner import PlanningEngine, TaskInterpreter
from aura.core.application import Application
from aura.core.config import Settings


@pytest.mark.asyncio
async def test_open_youtube_routes_to_browser_open_tab_and_chrome(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.planner.website"))
    await app.start()
    try:
        specs = app.tool_registry.list_specs()
        interpreter = TaskInterpreter()
        planner = PlanningEngine(app.tool_registry)

        goal_yt = interpreter.interpret("open youtube", available_tools=specs)
        assert goal_yt.requested_tool_name == "browser_open_tab"
        plan_yt = await planner.create_plan(goal_yt, use_llm=False)
        assert plan_yt.steps[0].tool_name == "browser_open_tab"
        assert plan_yt.steps[0].arguments == {"url": "https://www.youtube.com"}

        goal_chrome = interpreter.interpret("open youtube in chrome", available_tools=specs)
        assert goal_chrome.requested_tool_name == "launch_application"
        plan_chrome = await planner.create_plan(goal_chrome, use_llm=False)
        assert plan_chrome.steps[0].tool_name == "launch_application"
        assert plan_chrome.steps[0].arguments == {
            "app_name": "chrome.exe",
            "arguments": ["https://www.youtube.com"],
        }

        goal_domain = interpreter.interpret("go to github.com", available_tools=specs)
        assert goal_domain.requested_tool_name == "browser_open_tab"
        plan_domain = await planner.create_plan(goal_domain, use_llm=False)
        assert plan_domain.steps[0].arguments == {"url": "https://github.com"}
    finally:
        await app.shutdown()
@pytest.mark.asyncio
async def test_open_website_with_search_query_builds_search_url(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.planner.website.search"))
    await app.start()
    try:
        specs = app.tool_registry.list_specs()
        interpreter = TaskInterpreter()
        planner = PlanningEngine(app.tool_registry)

        goal_yt = interpreter.interpret(
            "open youtube and search techno gamerz",
            available_tools=specs,
        )
        assert goal_yt.requested_tool_name == "browser_open_tab"
        plan_yt = await planner.create_plan(goal_yt, use_llm=False)
        assert plan_yt.steps[0].arguments == {
            "url": "https://www.youtube.com/results?search_query=techno+gamerz"
        }

        goal_chrome = interpreter.interpret(
            "open youtube and search for techno gamerz in chrome",
            available_tools=specs,
        )
        assert goal_chrome.requested_tool_name == "launch_application"
        plan_chrome = await planner.create_plan(goal_chrome, use_llm=False)
        assert plan_chrome.steps[0].arguments == {
            "app_name": "chrome.exe",
            "arguments": ["https://www.youtube.com/results?search_query=techno+gamerz"],
        }
    finally:
        await app.shutdown()
