"""Unit tests for authorized ripgrep fast-path and pure-Python fallback behavior."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from aura.security.external_intake import AuthorizedExternalRegistry
from aura.tools.ripgrep_search import (
    RIPGREP_SOURCE_ID,
    default_ripgrep_manifest,
    run_ripgrep_search,
)


def test_ripgrep_returns_none_when_revoked(tmp_path: Path) -> None:
    registry = AuthorizedExternalRegistry()
    registry.register(default_ripgrep_manifest())
    registry.revoke(RIPGREP_SOURCE_ID, reason="Disabled for test")

    result = run_ripgrep_search(
        (tmp_path,),
        query="needle",
        registry=registry,
        rg_executable="rg",
    )
    assert result is None


def test_ripgrep_parses_json_matches_without_shell(tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    target.write_text("hello world\n", encoding="utf-8")
    ndjson = json.dumps(
        {
            "type": "match",
            "data": {
                "path": {"text": str(target)},
                "line_number": 1,
                "lines": {"text": "hello world\n"},
            },
        }
    )
    completed = subprocess.CompletedProcess(
        args=["rg"], returncode=0, stdout=ndjson + "\n", stderr=""
    )

    with patch("aura.tools.ripgrep_search.subprocess.run", return_value=completed) as run_mock:
        hits = run_ripgrep_search((tmp_path,), query="hello", rg_executable="rg")

    assert hits is not None
    assert len(hits) == 1
    assert hits[0].path == target
    assert hits[0].line_number == 1
    assert run_mock.call_args.kwargs["shell"] is False


def test_ripgrep_falls_back_on_timeout_or_missing_binary(tmp_path: Path) -> None:
    with patch(
        "aura.tools.ripgrep_search.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["rg"], timeout=5.0),
    ):
        assert run_ripgrep_search((tmp_path,), query="needle", rg_executable="rg") is None

    with patch("aura.tools.ripgrep_search.shutil.which", return_value=None):
        assert run_ripgrep_search((tmp_path,), query="needle") is None
