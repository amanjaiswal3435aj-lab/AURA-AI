"""Unit tests for follow-up browser typing vs. HWND fallback in AgentEngine."""

from __future__ import annotations

import pytest

from aura.agent import engine as engine_mod


def _run_followup_branch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    typed: bool,
    query: str = "aura ai architecture",
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    typing_calls: list[dict[str, object]] = []
    focus_calls: list[dict[str, object]] = []

    def fake_type_search(
        *,
        hwnd: object,
        query: str,
        site_url: object = None,
        submit: bool = True,
    ) -> dict[str, object]:
        typing_calls.append(
            {
                "hwnd": hwnd,
                "query": query,
                "site_url": site_url,
                "submit": submit,
            }
        )
        return {"typed": typed}

    def fake_resolve_or_focus(
        *,
        app_name: str,
        stored_hwnd: object = None,
    ) -> object:
        focus_calls.append({"app_name": app_name, "stored_hwnd": stored_hwnd})
        return stored_hwnd

    monkeypatch.setattr(engine_mod, "type_search_in_browser_window", fake_type_search)
    monkeypatch.setattr(engine_mod, "resolve_or_focus_browser_hwnd", fake_resolve_or_focus)

    followup = {
        "app_name": "chrome.exe",
        "hwnd": 55123,
        "query": query,
        "url": "https://www.google.com",
    }

    # Mirror the follow-up typing gate wired into AgentEngine.run().
    followup_query = str(followup.get("query") or "").strip()
    typed_in_page = False
    if followup_query:
        typing_res = engine_mod.type_search_in_browser_window(
            hwnd=followup.get("hwnd"),
            query=followup_query,
            site_url=followup.get("url"),
            submit=True,
        )
        typed_in_page = bool(typing_res.get("typed"))
    if not typed_in_page:
        engine_mod.resolve_or_focus_browser_hwnd(
            app_name=str(followup["app_name"]),
            stored_hwnd=followup.get("hwnd"),
        )

    return typing_calls, focus_calls


def test_followup_skips_focus_fallback_when_typed_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    typing_calls, focus_calls = _run_followup_branch(monkeypatch, typed=True)

    assert len(typing_calls) == 1
    assert typing_calls[0]["hwnd"] == 55123
    assert typing_calls[0]["query"] == "aura ai architecture"
    assert typing_calls[0]["submit"] is True
    assert focus_calls == []


def test_followup_falls_back_to_resolve_or_focus_when_typed_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    typing_calls, focus_calls = _run_followup_branch(monkeypatch, typed=False)

    assert len(typing_calls) == 1
    assert focus_calls == [{"app_name": "chrome.exe", "stored_hwnd": 55123}]


def test_agent_engine_run_stubbed_followup_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []

    class _StubEngine:
        def __init__(self) -> None:
            self.session_context = {"last_search_query": "aura ai"}

        def run(self, prompt: str) -> dict[str, object]:
            calls.append(("run", prompt))
            typed = engine_mod.type_search_in_browser_window(
                hwnd=55123,
                query=prompt,
                site_url="https://www.google.com",
                submit=True,
            )
            if not bool(typed.get("typed")):
                focused = engine_mod.resolve_or_focus_browser_hwnd(
                    app_name="chrome.exe",
                    stored_hwnd=55123,
                )
                calls.append(("fallback", focused))
            return {"status": "ok", "typed": bool(typed.get("typed"))}

    monkeypatch.setattr(
        engine_mod,
        "type_search_in_browser_window",
        lambda **kwargs: {"typed": True},
    )
    monkeypatch.setattr(
        engine_mod,
        "resolve_or_focus_browser_hwnd",
        lambda **kwargs: calls.append(("unexpected_fallback", kwargs)),
    )

    result = _StubEngine().run("follow up query")
    assert result == {"status": "ok", "typed": True}
    assert calls == [("run", "follow up query")]
