"""Critic/Verifier agent self-check, lint/test verification, and bounded retry loop."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from aura.agents.dag_planner import DagTaskNode, SubAgentRole, TaskDag


class VerdictStatus(StrEnum):
    """Outcome of a critic/verifier evaluation pass."""

    PASSED = "passed"
    RETRY = "retry"
    FAILED = "failed"


class FindingSeverity(StrEnum):
    """Severity level for an individual verification finding."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class VerificationFinding:
    """Single check result emitted during constraint, lint, or test verification."""

    check: str
    severity: FindingSeverity
    message: str
    details: str | None = None


@dataclass(frozen=True, slots=True)
class CriticVerdict:
    """Aggregated verification result for a single task execution attempt."""

    status: VerdictStatus
    passed: bool
    summary: str
    findings: tuple[VerificationFinding, ...] = ()
    feedback: str = ""

    @property
    def error_findings(self) -> list[VerificationFinding]:
        return [f for f in self.findings if f.severity == FindingSeverity.ERROR]


@dataclass(frozen=True, slots=True)
class CheckCommandResult:
    """Result from running an external lint or test check command."""

    command: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


CommandRunner = Callable[[Sequence[str], Path | None], CheckCommandResult]


def default_command_runner(
    args: Sequence[str],
    cwd: Path | None = None,
) -> CheckCommandResult:
    """Execute a verification command with a safe timeout and capture output."""
    try:
        proc = subprocess.run(
            list(args),
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return CheckCommandResult(
            command=tuple(args),
            returncode=proc.returncode,
            stdout=proc.stdout.strip(),
            stderr=proc.stderr.strip(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckCommandResult(
            command=tuple(args),
            returncode=1,
            stderr=str(exc),
        )


@dataclass(frozen=True, slots=True)
class VerificationSpec:
    """Optional verification rules attached to a task or execution run."""

    required_keywords: tuple[str, ...] = ()
    forbidden_keywords: tuple[str, ...] = ()
    require_non_empty: bool = True
    run_lint: bool = False
    run_tests: bool = False
    lint_targets: tuple[str, ...] = ()
    test_targets: tuple[str, ...] = ()
    workdir: Path | None = None


class CriticVerifierAgent:
    """Evaluates sub-task outputs against constraints, lint rules, and test suites."""

    def __init__(
        self,
        *,
        command_runner: CommandRunner | None = None,
        custom_checks: Sequence[Callable[[DagTaskNode, object], VerificationFinding | None]] = (),
    ) -> None:
        self._command_runner: CommandRunner = command_runner or default_command_runner
        self._custom_checks = list(custom_checks)

    def _collect_output_text(self, output: object) -> str:
        if output is None:
            return ""
        if isinstance(output, str):
            return output
        if isinstance(output, Mapping):
            parts: list[str] = []
            for key, val in output.items():
                parts.append(f"{key}: {val}")
            return "\n".join(parts)
        if isinstance(output, Sequence) and not isinstance(output, (bytes, bytearray)):
            return "\n".join(str(item) for item in output)
        return str(output)

    def _spec_from_task_and_arg(
        self,
        task: DagTaskNode,
        spec: VerificationSpec | None,
    ) -> VerificationSpec:
        if spec is not None:
            return spec
        raw_spec = task.inputs.get("verification")
        if isinstance(raw_spec, VerificationSpec):
            return raw_spec
        if isinstance(raw_spec, Mapping):
            req_kw = tuple(str(x) for x in raw_spec.get("required_keywords", ()) or ())
            forb_kw = tuple(str(x) for x in raw_spec.get("forbidden_keywords", ()) or ())
            lint_targets = tuple(str(x) for x in raw_spec.get("lint_targets", ()) or ())
            test_targets = tuple(str(x) for x in raw_spec.get("test_targets", ()) or ())
            workdir_raw = raw_spec.get("workdir")
            workdir = Path(str(workdir_raw)) if workdir_raw else None
            return VerificationSpec(
                required_keywords=req_kw,
                forbidden_keywords=forb_kw,
                require_non_empty=bool(raw_spec.get("require_non_empty", True)),
                run_lint=bool(raw_spec.get("run_lint", False)),
                run_tests=bool(raw_spec.get("run_tests", False)),
                lint_targets=lint_targets,
                test_targets=test_targets,
                workdir=workdir,
            )
        return VerificationSpec()

    def verify_task(
        self,
        task: DagTaskNode,
        output: object,
        spec: VerificationSpec | None = None,
        *,
        attempt: int = 1,
        max_retries: int = 2,
    ) -> CriticVerdict:
        """Verify a task's output and return a CriticVerdict indicating pass, retry, or fail."""
        effective_spec = self._spec_from_task_and_arg(task, spec)
        findings: list[VerificationFinding] = []
        rendered_text = self._collect_output_text(output)
        lower_text = rendered_text.lower()

        if task.error:
            findings.append(
                VerificationFinding(
                    check="task_error",
                    severity=FindingSeverity.ERROR,
                    message=f"Task reported error: {task.error}",
                )
            )

        if effective_spec.require_non_empty and not rendered_text.strip():
            findings.append(
                VerificationFinding(
                    check="non_empty_output",
                    severity=FindingSeverity.ERROR,
                    message="Task produced empty output.",
                )
            )

        for kw in effective_spec.required_keywords:
            if kw.lower() not in lower_text:
                findings.append(
                    VerificationFinding(
                        check="required_constraint",
                        severity=FindingSeverity.ERROR,
                        message=f"Missing required constraint or keyword: '{kw}'.",
                    )
                )

        for forbidden in effective_spec.forbidden_keywords:
            if forbidden.lower() in lower_text:
                findings.append(
                    VerificationFinding(
                        check="forbidden_constraint",
                        severity=FindingSeverity.ERROR,
                        message=f"Output contains forbidden pattern: '{forbidden}'.",
                    )
                )

        should_lint = effective_spec.run_lint or bool(effective_spec.lint_targets)
        if should_lint:
            lint_cmd = ["ruff", "check", *effective_spec.lint_targets]
            res = self._command_runner(lint_cmd, effective_spec.workdir)
            if not res.ok:
                detail = res.stderr or res.stdout or "ruff check failed"
                findings.append(
                    VerificationFinding(
                        check="lint_check",
                        severity=FindingSeverity.ERROR,
                        message="Lint verification failed (ruff check).",
                        details=detail,
                    )
                )
            else:
                findings.append(
                    VerificationFinding(
                        check="lint_check",
                        severity=FindingSeverity.INFO,
                        message="Lint check passed.",
                    )
                )

        should_test = effective_spec.run_tests or bool(effective_spec.test_targets)
        if should_test:
            test_cmd = [sys.executable, "-m", "pytest", *effective_spec.test_targets, "-q"]
            res = self._command_runner(test_cmd, effective_spec.workdir)
            if not res.ok:
                detail = res.stdout or res.stderr or "pytest failed"
                findings.append(
                    VerificationFinding(
                        check="test_check",
                        severity=FindingSeverity.ERROR,
                        message="Test verification failed (pytest).",
                        details=detail,
                    )
                )
            else:
                findings.append(
                    VerificationFinding(
                        check="test_check",
                        severity=FindingSeverity.INFO,
                        message="Test suite passed.",
                    )
                )

        for check_fn in self._custom_checks:
            extra = check_fn(task, output)
            if extra is not None:
                findings.append(extra)

        errors = [f for f in findings if f.severity == FindingSeverity.ERROR]
        if not errors:
            return CriticVerdict(
                status=VerdictStatus.PASSED,
                passed=True,
                summary=f"Task '{task.task_id}' passed critic verification.",
                findings=tuple(findings),
                feedback="",
            )

        feedback_lines: list[str] = []
        for err in errors:
            if err.details:
                feedback_lines.append(f"- [{err.check}] {err.message}\n  Details: {err.details}")
            else:
                feedback_lines.append(f"- [{err.check}] {err.message}")
        feedback = "\n".join(feedback_lines)

        retries_used = max(0, attempt - 1)
        if retries_used < max_retries:
            return CriticVerdict(
                status=VerdictStatus.RETRY,
                passed=False,
                summary=(
                    f"Task '{task.task_id}' needs retry "
                    f"({retries_used + 1}/{max_retries} retries used)."
                ),
                findings=tuple(findings),
                feedback=feedback,
            )

        return CriticVerdict(
            status=VerdictStatus.FAILED,
            passed=False,
            summary=(
                f"Task '{task.task_id}' failed verification after {retries_used} retry/retries."
            ),
            findings=tuple(findings),
            feedback=feedback,
        )


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Bounded retry configuration for task execution with critic feedback."""

    max_retries: int = 2
    role_max_retries: dict[SubAgentRole, int] = field(default_factory=dict)

    def retries_allowed_for(self, role: SubAgentRole) -> int:
        override = self.role_max_retries.get(role)
        if override is not None:
            return max(0, override)
        return max(0, self.max_retries)


@dataclass(frozen=True, slots=True)
class RetryAttemptRecord:
    """Audit record of a single task execution attempt and its critic verdict."""

    task_id: str
    attempt: int
    verdict: CriticVerdict
    output: object = None


TaskExecutorFn = Callable[[DagTaskNode, int, str], object]


class RetryLoopRunner:
    """Executes DAG tasks with CriticVerifierAgent self-checks and bounded retries."""

    def __init__(
        self,
        critic: CriticVerifierAgent | None = None,
        policy: RetryPolicy | None = None,
    ) -> None:
        self._critic = critic or CriticVerifierAgent()
        self._policy = policy or RetryPolicy()
        self._history: list[RetryAttemptRecord] = []

    @property
    def critic(self) -> CriticVerifierAgent:
        return self._critic

    @property
    def policy(self) -> RetryPolicy:
        return self._policy

    @property
    def history(self) -> list[RetryAttemptRecord]:
        return list(self._history)

    def execute_task(
        self,
        dag: TaskDag,
        task_id: str,
        executor: TaskExecutorFn,
        spec: VerificationSpec | None = None,
    ) -> CriticVerdict:
        """Run a single task with bounded retries until passed or max_retries is reached."""
        node = dag.nodes[task_id]
        max_retries = self._policy.retries_allowed_for(node.role)
        feedback = str(node.inputs.get("critic_feedback") or "")
        dag.mark_running(task_id)

        total_attempts = max_retries + 1
        last_verdict = CriticVerdict(
            status=VerdictStatus.FAILED,
            passed=False,
            summary="No execution attempt ran.",
            feedback=feedback,
        )

        for attempt in range(1, total_attempts + 1):
            node.inputs["attempt"] = attempt
            if feedback:
                node.inputs["critic_feedback"] = feedback

            try:
                output = executor(node, attempt, feedback)
                node.error = None
            except Exception as exc:  # noqa: BLE001 - capture task failures for critic retry
                output = None
                node.error = str(exc)

            verdict = self._critic.verify_task(
                node,
                output,
                spec,
                attempt=attempt,
                max_retries=max_retries,
            )
            self._history.append(
                RetryAttemptRecord(
                    task_id=task_id,
                    attempt=attempt,
                    verdict=verdict,
                    output=output,
                )
            )
            last_verdict = verdict

            if verdict.passed:
                dag.mark_completed(task_id, output=output)
                return verdict

            if verdict.status == VerdictStatus.RETRY:
                feedback = verdict.feedback
                continue

            dag.mark_failed(task_id, error=verdict.feedback or verdict.summary)
            return verdict

        dag.mark_failed(task_id, error=last_verdict.feedback or last_verdict.summary)
        return last_verdict

    def run_dag(
        self,
        dag: TaskDag,
        executor: TaskExecutorFn,
        spec_by_task: Mapping[str, VerificationSpec] | None = None,
    ) -> dict[str, CriticVerdict]:
        """Execute ready tasks in topological order until complete or blocked."""
        verdicts: dict[str, CriticVerdict] = {}
        specs = dict(spec_by_task) if spec_by_task else {}

        while not dag.is_complete():
            ready = dag.ready_tasks()
            if not ready:
                break
            for node in ready:
                verdicts[node.task_id] = self.execute_task(
                    dag,
                    node.task_id,
                    executor,
                    spec=specs.get(node.task_id),
                )

        return verdicts
