"""Unit tests for Section 5 web_research tools (Items 46-48)."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from aura.tools.web_research import FetchedPage, create_web_research_tools


class FakeWebBackend:
    def __init__(self) -> None:
        self.version = 1

    async def fetch_text(self, url: str, *, timeout_seconds: float = 15.0) -> FetchedPage:
        _ = timeout_seconds
        if "table" in url:
            body = (
                "<html><body><table>"
                "<tr><th>Tool</th><th>Score</th></tr>"
                "<tr><td>AURA</td><td>99</td></tr>"
                "</table></body></html>"
            )
            return FetchedPage(url=url, status_code=200, text=body)
        if "release" in url:
            return FetchedPage(
                url=url,
                status_code=200,
                text=f"<html><body><h1>Release v{self.version}.0</h1></body></html>",
            )
        return FetchedPage(url=url, status_code=200, text="Greater Noida: +24C Clear")


@pytest.mark.asyncio
async def test_web_tables_watch_and_briefing_tools(tmp_path: Path) -> None:
    backend = FakeWebBackend()
    tools = {
        t.metadata.name: t
        for t in create_web_research_tools(
            approved_directories=(tmp_path,),
            data_dir=tmp_path / "data",
            backend=backend,
        )
    }
    assert len(tools) == 3

    # Item 47: Extract web table -> CSV
    csv_out = tmp_path / "out" / "scores.csv"
    t_res = await tools["extract_web_tables_to_csv"].execute(
        tools["extract_web_tables_to_csv"].input_model(
            url="https://example.com/table",
            output_csv_path=str(csv_out),
        )
    )
    assert t_res.rows_written == 2 and t_res.columns_count == 2
    with csv_out.open("r", encoding="utf-8") as fh:
        assert list(csv.reader(fh)) == [["Tool", "Score"], ["AURA", "99"]]

    # Item 48: Watch webpage changes across two runs
    w1 = await tools["watch_webpage_changes"].execute(
        tools["watch_webpage_changes"].input_model(
            url="https://example.com/release",
            watch_name="aura_rel",
        )
    )
    assert w1.first_seen is True and w1.changed is False

    backend.version = 2
    w2 = await tools["watch_webpage_changes"].execute(
        tools["watch_webpage_changes"].input_model(
            url="https://example.com/release",
            watch_name="aura_rel",
        )
    )
    assert w2.first_seen is False and w2.changed is True

    # Item 46: Prefetch daily briefing snapshot
    b_res = await tools["prefetch_daily_briefing"].execute(
        tools["prefetch_daily_briefing"].input_model(
            sources=("https://example.com/weather",),
        )
    )
    assert b_res.succeeded_count == 1
    assert Path(b_res.cache_markdown_path).exists()
    assert Path(b_res.cache_json_path).exists()
