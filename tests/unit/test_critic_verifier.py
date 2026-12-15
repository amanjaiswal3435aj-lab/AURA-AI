"""Unit tests for Slice 2.2: Critic/Verifier agent and bounded retry loop."""

from __future__ import annotations

from pathlib import Path

from aura.agents.critic_verifier import (
    CheckCommandResult,
    CriticVerifierAgent,
    RetryLoopRunner,
    RetryPolicy,
    VerdictStatus,
    VerificationSpec,
)
from aura.agents.dag_planner import DagTaskNode, SubAgentRole, TaskDag, TaskNodeStatus


def test_critic_retries_missing_constraint_then_passes() -> None:
    dag = TaskDag(
        "Implement rate limiter",
        [DagTaskNode("t1", "Rate limiter", "Write middleware", SubAgentRole.CODING)],
    )
    critic = CriticVerifierAgent()
    runner = RetryLoopRunner(critic=critic, policy=RetryPolicy(max_retries=2))
    spec = VerificationSpec(required_keywords=("429", "Retry-After"))

    seen_feedback: list[str] = []

    def _executor(_node: DagTaskNode, attempt: int, feedback: str) -> str:
        seen_feedback.append(feedback)
        if attempt == 1:
            return "Middleware returns HTTP 429 on limit exceeded."
        return "Middleware returns HTTP 429 with Retry-After header."

    verdict = runner.execute_task(dag, "t1", _executor, spec=spec)
    assert verdict.passed is True
    assert verdict.status == VerdictStatus.PASSED
    assert dag.nodes["t1"].status == TaskNodeStatus.COMPLETED
    assert len(runner.history) == 2
    assert runner.history[0].verdict.status == VerdictStatus.RETRY
    assert "Retry-After" in seen_feedback[1]


def test_critic_exhausts_retries_and_cascades_failure_in_dag() -> None:
    t1 = DagTaskNode("t1", "Build parser", "Parse logs", SubAgentRole.CODING)
    t2 = DagTaskNode(
        "t2", "Send report", "Email summary", SubAgentRole.COMMUNICATIONS, depends_on=["t1"]
    )
    dag = TaskDag("Log pipeline", [t1, t2])

    runner = RetryLoopRunner(
        critic=CriticVerifierAgent(),
        policy=RetryPolicy(max_retries=1),
    )
    spec = VerificationSpec(required_keywords=("JSON",))

    def _always_plain(_node: DagTaskNode, _attempt: int, _feedback: str) -> str:
        return "plain text output only"

    verdicts = runner.run_dag(dag, _always_plain, spec_by_task={"t1": spec})
    assert verdicts["t1"].status == VerdictStatus.FAILED
    assert dag.nodes["t1"].status == TaskNodeStatus.FAILED
    assert dag.nodes["t2"].status == TaskNodeStatus.BLOCKED
    assert len(runner.history) == 2


def test_critic_runs_lint_and_test_commands_via_runner(tmp_path: Path) -> None:
    commands_seen: list[tuple[str, ...]] = []

    def _fake_runner(args: object, _cwd: Path | None) -> CheckCommandResult:
        cmd_tuple = tuple(str(x) for x in args)  # type: ignore[union-attr]
        commands_seen.append(cmd_tuple)
        if len(commands_seen) == 1:
            return CheckCommandResult(
                command=cmd_tuple,
                returncode=1,
                stderr="E501 line too long",
            )
        return CheckCommandResult(
            command=cmd_tuple,
            returncode=0,
            stdout="All checks passed!",
        )

    critic = CriticVerifierAgent(command_runner=_fake_runner)
    runner = RetryLoopRunner(critic=critic, policy=RetryPolicy(max_retries=2))
    dag = TaskDag(
        "Verify module",
        [DagTaskNode("t1", "Lint and test", "Check quality", SubAgentRole.CODING)],
    )
    spec = VerificationSpec(
        run_lint=True,
        lint_targets=("src/aura/agents/dag_planner.py",),
        run_tests=True,
        test_targets=("tests/unit/test_dag_planner.py",),
        workdir=tmp_path,
    )

    verdict = runner.execute_task(
        dag,
        "t1",
        lambda _n, _a, _fb: "module updated",
        spec=spec,
    )
    assert verdict.passed is True
    assert dag.nodes["t1"].status == TaskNodeStatus.COMPLETED
    # Attempt 1 failed lint -> Attempt 2 ran lint (ok) + pytest (ok)
    assert any("ruff" in part for cmd in commands_seen for part in cmd)
    assert any("pytest" in part for cmd in commands_seen for part in cmd)
