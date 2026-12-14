"""Unit tests for dev_ops: validated commands, Git automation, and pytest/ruff."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.dev_ops import (
    CommandRunResult,
    create_dev_ops_tools,
    parse_pytest_output,
)
from aura.tools.exceptions import ToolExecutionError


class FakeDevOpsBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], Path]] = []

    def run_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_seconds: float,
    ) -> CommandRunResult:
        _ = timeout_seconds
        cmd = tuple(argv)
        self.calls.append((cmd, cwd))

        if cmd[:3] == ("git", "status", "--porcelain=v1"):
            stdout = (
                "## main...origin/main\nM  src/aura/app.py\n M README.md\n?? .env\n?? notes.txt\n"
            )
            return CommandRunResult(cmd, str(cwd), 0, stdout, "", 12)
        if cmd[:3] == ("git", "rev-parse", "--short"):
            return CommandRunResult(cmd, str(cwd), 0, "a1b2c3d\n", "", 5)
        if cmd[:2] == ("git", "log"):
            return CommandRunResult(cmd, str(cwd), 0, "a1b2c3d feat: add dev_ops\n", "", 8)
        if cmd[:2] == ("git", "diff"):
            return CommandRunResult(cmd, str(cwd), 0, " README.md | 2 +-\n", "", 7)
        if cmd[0] == "pytest":
            stdout = (
                "FAILED tests/unit/test_sample.py::test_fail - AssertionError: boom\n"
                "E   AssertionError: boom\n"
                "1 failed, 12 passed, 1 skipped in 0.45s\n"
            )
            return CommandRunResult(cmd, str(cwd), 1, stdout, "", 450)
        return CommandRunResult(cmd, str(cwd), 0, "ok\n", "", 10)


def test_parse_pytest_output_extracts_counts_and_failures() -> None:
    sample = (
        "FAILED tests/unit/test_a.py::test_one - AssertionError: bad\n"
        "E   AssertionError: bad\n"
        "1 failed, 9 passed, 2 skipped in 1.2s\n"
    )
    counts, failed, excerpt = parse_pytest_output(sample, "")
    assert counts == {"passed": 9, "failed": 1, "errors": 0, "skipped": 2}
    assert failed == ("tests/unit/test_a.py::test_one",)
    assert "AssertionError" in excerpt


@pytest.mark.asyncio
async def test_dev_ops_command_allowlist_git_secret_guard_and_pytest(tmp_path: Path) -> None:
    backend = FakeDevOpsBackend()
    tools = {
        t.metadata.name: t
        for t in create_dev_ops_tools(approved_directories=(tmp_path,), backend=backend)
    }
    assert len(tools) == 5

    # Validated command allows safe dev CLIs and blocks shell spawners / destructive git flags
    ok_cmd = await tools["run_validated_command"].execute(
        tools["run_validated_command"].input_model(
            command=("ruff", "check", "src"),
            directory=str(tmp_path),
        )
    )
    assert ok_cmd.succeeded is True

    with pytest.raises(ToolExecutionError, match="not in the developer command allowlist"):
        await tools["run_validated_command"].execute(
            tools["run_validated_command"].input_model(
                command=("powershell", "-Command", "dir"),
                directory=str(tmp_path),
            )
        )

    with pytest.raises(ToolExecutionError, match="git_destructive_action"):
        await tools["run_validated_command"].execute(
            tools["run_validated_command"].input_model(
                command=("git", "reset", "--hard", "HEAD"),
                directory=str(tmp_path),
            )
        )

    # Read-only Git inspection
    insp = await tools["git_inspect_repo"].execute(
        tools["git_inspect_repo"].input_model(directory=str(tmp_path))
    )
    assert insp.branch == "main"
    assert insp.head_sha == "a1b2c3d"
    assert insp.is_clean is False
    assert insp.staged_files == ("src/aura/app.py",)
    assert insp.unstaged_files == ("README.md",)
    assert ".env" in insp.untracked_files

    # Bulk staging automatically skips .env
    stage_res = await tools["git_workflow_action"].execute(
        tools["git_workflow_action"].input_model(
            action="stage",
            stage_all=True,
            directory=str(tmp_path),
        )
    )
    assert stage_res.succeeded is True
    assert ".env" in stage_res.skipped_sensitive_files
    last_git_add = backend.calls[-1][0]
    assert ".env" not in last_git_add and "notes.txt" in last_git_add

    # Destructive Git refuses deleting main without force=True
    with pytest.raises(ToolExecutionError, match="protected branch"):
        await tools["git_destructive_action"].execute(
            tools["git_destructive_action"].input_model(
                action="delete_branch",
                branch_name="main",
                directory=str(tmp_path),
            )
        )

    # Pytest runner parses structured failure metadata
    test_res = await tools["run_tests_and_lint"].execute(
        tools["run_tests_and_lint"].input_model(
            runner="pytest",
            directory=str(tmp_path),
            targets=("tests/unit",),
        )
    )
    assert test_res.succeeded is False
    assert test_res.passed_count == 12
    assert test_res.failed_count == 1
    assert test_res.skipped_count == 1
    assert test_res.failed_tests == ("tests/unit/test_sample.py::test_fail",)


def test_dev_ops_policy_tiers(tmp_path: Path) -> None:
    tools = {t.metadata.name: t for t in create_dev_ops_tools(approved_directories=(tmp_path,))}

    strict = PolicyEngine(
        PolicyConfig(
            approved_directories=(tmp_path,),
            allow_destructive_with_approval=False,
        )
    )
    assert (
        strict.evaluate(tools["git_inspect_repo"].metadata, {"directory": str(tmp_path)}).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        strict.evaluate(
            tools["git_workflow_action"].metadata,
            {"action": "commit", "message": "test", "directory": str(tmp_path)},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        strict.evaluate(
            tools["run_tests_and_lint"].metadata,
            {"runner": "pytest", "directory": str(tmp_path)},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        strict.evaluate(
            tools["git_destructive_action"].metadata,
            {"action": "reset_hard", "target_ref": "HEAD", "directory": str(tmp_path)},
        ).decision
        is PolicyDecisionKind.DENY
    )

    # Outside approved directory is denied even for READ_ONLY git_inspect_repo
    outside = str(tmp_path.parent / "unapproved_folder")
    assert (
        strict.evaluate(tools["git_inspect_repo"].metadata, {"directory": outside}).decision
        is PolicyDecisionKind.DENY
    )
