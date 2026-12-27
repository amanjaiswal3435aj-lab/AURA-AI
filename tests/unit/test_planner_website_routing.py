"""Unit tests for deterministic website-opening routing in planner.py."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from aura.agent.planner import PlanningEngine, TaskInterpreter
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools.windows_apps import LaunchApplicationOutput


@pytest.mark.asyncio
async def test_open_youtube_routes_to_desktop_browser_and_playwright_override(
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.planner.website"))
    await app.start()
    try:
        specs = app.tool_registry.list_specs()
        interpreter = TaskInterpreter()
        planner = PlanningEngine(app.tool_registry)

        goal_yt = interpreter.interpret("open youtube", available_tools=specs)
        assert goal_yt.requested_tool_name == "launch_application"
        plan_yt = await planner.create_plan(goal_yt, use_llm=False)
        assert plan_yt.steps[0].tool_name == "launch_application"
        assert plan_yt.steps[0].arguments["app_name"] in {"chrome.exe", "msedge.exe"}
        assert plan_yt.steps[0].arguments["arguments"] == ["https://www.youtube.com"]

        goal_chrome = interpreter.interpret("open youtube in chrome", available_tools=specs)
        assert goal_chrome.requested_tool_name == "launch_application"
        plan_chrome = await planner.create_plan(goal_chrome, use_llm=False)
        assert plan_chrome.steps[0].tool_name == "launch_application"
        assert plan_chrome.steps[0].arguments == {
            "app_name": "chrome.exe",
            "arguments": ["https://www.youtube.com"],
        }

        goal_edge = interpreter.interpret("open youtube in edge", available_tools=specs)
        assert goal_edge.requested_tool_name == "launch_application"
        plan_edge = await planner.create_plan(goal_edge, use_llm=False)
        assert plan_edge.steps[0].arguments == {
            "app_name": "msedge.exe",
            "arguments": ["https://www.youtube.com"],
        }

        goal_pw = interpreter.interpret("open youtube in playwright", available_tools=specs)
        assert goal_pw.requested_tool_name == "browser_open_tab"
        plan_pw = await planner.create_plan(goal_pw, use_llm=False)
        assert plan_pw.steps[0].tool_name == "browser_open_tab"
        assert plan_pw.steps[0].arguments == {"url": "https://www.youtube.com"}

        goal_domain = interpreter.interpret("go to github.com", available_tools=specs)
        assert goal_domain.requested_tool_name == "launch_application"
        plan_domain = await planner.create_plan(goal_domain, use_llm=False)
        assert plan_domain.steps[0].arguments["arguments"] == ["https://github.com"]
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
        assert goal_yt.requested_tool_name == "launch_application"
        plan_yt = await planner.create_plan(goal_yt, use_llm=False)
        assert plan_yt.steps[0].arguments["app_name"] in {"chrome.exe", "msedge.exe"}
        assert plan_yt.steps[0].arguments["arguments"] == [
            "https://www.youtube.com/results?search_query=techno+gamerz"
        ]

        goal_pw = interpreter.interpret(
            "open youtube and search for techno gamerz in playwright",
            available_tools=specs,
        )
        assert goal_pw.requested_tool_name == "browser_open_tab"
        plan_pw = await planner.create_plan(goal_pw, use_llm=False)
        assert plan_pw.steps[0].arguments == {
            "url": "https://www.youtube.com/results?search_query=techno+gamerz"
        }
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_direct_website_open_bypasses_react_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_use_react_loop=True,
        agent_autonomous_execution=True,
        agent_allow_unrestricted_applications=True,
    )
    app = Application(settings, logging.getLogger("test.aura.planner.website.react_bypass"))
    await app.start()
    try:
        react_called = False

        async def _fail_if_react_called(*args: object, **kwargs: object) -> object:
            nonlocal react_called
            react_called = True
            raise AssertionError("_run_react_loop should not be called for direct website opens")

        launch_calls: list[dict[str, object]] = []
        launch_tool = app.tool_registry.get("launch_application")

        async def _fake_execute(validated_input: Any) -> LaunchApplicationOutput:
            launch_calls.append(
                {
                    "app_name": validated_input.app_name,
                    "arguments": list(validated_input.arguments),
                }
            )
            return LaunchApplicationOutput(
                app_name=validated_input.app_name,
                executable_path=f"C:/Chrome/{validated_input.app_name}",
                pid=4242,
                launched=True,
            )

        monkeypatch.setattr(app.agent_engine, "_run_react_loop", _fail_if_react_called)
        monkeypatch.setattr(launch_tool, "execute", _fake_execute)

        result = await app.agent_engine.run(
            "open youtube and search techno gamerz",
            use_react_loop=True,
            use_llm_synthesis=False,
        )

        assert react_called is False
        assert result.status.value == "completed"
        assert len(launch_calls) == 1
        assert launch_calls[0]["app_name"] in {"chrome.exe", "msedge.exe"}
        assert launch_calls[0]["arguments"] == [
            "https://www.youtube.com/results?search_query=techno+gamerz"
        ]
    finally:
        await app.shutdown()
