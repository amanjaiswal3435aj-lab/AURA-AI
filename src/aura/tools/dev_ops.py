"""Coding, Git automation, test/lint runner, and validated developer command tools."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field, model_validator

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import is_path_within_approved_roots, resolve_approved_path

ALLOWED_DEV_EXECUTABLES = frozenset(
    {
        "python",
        "py",
        "uv",
        "pytest",
        "ruff",
        "mypy",
        "git",
        "pip",
        "node",
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "cargo",
        "go",
        "dotnet",
        "java",
        "javac",
    }
)

BLOCKED_EXECUTABLES = frozenset(
    {
        "cmd",
        "powershell",
        "pwsh",
        "bash",
        "sh",
        "wsl",
        "reg",
        "regedit",
        "net",
        "netsh",
        "sc",
        "schtasks",
        "diskpart",
        "bcdedit",
        "format",
        "shutdown",
        "taskkill",
        "wmic",
    }
)

_SENSITIVE_STAGE_PATTERNS = (
    ".env",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    "secrets.json",
)

_GIT_DESTRUCTIVE_FLAGS = frozenset({"--hard", "--force", "-f", "--force-with-lease", "-D"})

_MAX_OUTPUT_BYTES = 12000

DiffMode = Literal["none", "stat", "unstaged", "staged"]
GitWorkflowOp = Literal[
    "stage",
    "unstage",
    "commit",
    "switch_branch",
    "stash",
    "stash_pop",
    "pull_ff_only",
    "push",
]
GitDestructiveOp = Literal[
    "reset_hard",
    "delete_branch",
    "force_push",
    "clean_untracked",
]
TestLintKind = Literal["pytest", "ruff_check", "ruff_format_check"]


@dataclass(frozen=True)
class CommandRunResult:
    argv: tuple[str, ...]
    cwd: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    truncated: bool = False


@runtime_checkable
class DevOpsBackend(Protocol):
    """Injectable subprocess backend so unit tests never mutate live Git repos."""

    def run_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_seconds: float,
    ) -> CommandRunResult: ...


def _truncate_text(text: str, limit: int = _MAX_OUTPUT_BYTES) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]", True


def _normalize_exe_name(raw: str) -> str:
    base = Path(raw.strip()).name.lower()
    for ext in (".exe", ".cmd", ".bat"):
        if base.endswith(ext):
            base = base[: -len(ext)]
    return base


def _is_sensitive_filename(rel_path: str) -> bool:
    low = rel_path.replace("\\", "/").lower()
    name = low.rsplit("/", 1)[-1]
    if name == ".env" or name.startswith(".env."):
        return True
    return any(name.endswith(pat) or name == pat for pat in _SENSITIVE_STAGE_PATTERNS)


def _validate_dev_argv(command: Sequence[str]) -> tuple[str, ...]:
    if not command:
        raise ToolExecutionError("Command argv list cannot be empty.")
    exe_raw = command[0].strip()
    if not exe_raw or any(sep in exe_raw for sep in ("/", "\\")):
        raise ToolExecutionError(
            "Provide a bare allowlisted executable name (e.g., 'pytest', 'uv', 'git', 'ruff'), "
            "not a raw path."
        )
    exe = _normalize_exe_name(exe_raw)
    if exe in BLOCKED_EXECUTABLES or exe not in ALLOWED_DEV_EXECUTABLES:
        allowed = ", ".join(sorted(ALLOWED_DEV_EXECUTABLES))
        raise ToolExecutionError(
            f"Executable '{exe_raw}' is not in the developer command allowlist ({allowed})."
        )
    args = tuple(str(a) for a in command[1:])
    if exe == "git":
        if any(a in _GIT_DESTRUCTIVE_FLAGS for a in args) or (
            args and args[0].lower() in {"clean", "rebase", "filter-branch", "filter-repo"}
        ):
            raise ToolExecutionError(
                "Destructive Git flags/subcommands are blocked in run_validated_command; "
                "use git_destructive_action instead."
            )
    if exe in {"python", "py"} and any(a == "-c" for a in args):
        raise ToolExecutionError(
            "Inline 'python -c' execution is blocked in run_validated_command; "
            "run a module (-m) or project script instead."
        )
    return (exe, *args)


class LocalDevOpsBackend:
    """Native Windows subprocess backend with shell=False and UTF-8 decoding."""

    @staticmethod
    def _resolve_binary(exe: str) -> str:
        if exe == "python":
            return sys.executable
        if exe in {"pytest", "ruff", "mypy"}:
            venv_candidate = Path(sys.executable).parent / f"{exe}.exe"
            if venv_candidate.exists():
                return str(venv_candidate)
        found = shutil.which(exe)
        if not found:
            raise ToolExecutionError(f"Executable '{exe}' is not installed or not on PATH.")
        return found

    def run_process(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_seconds: float,
    ) -> CommandRunResult:
        resolved_exe = self._resolve_binary(argv[0])
        exec_argv = [resolved_exe, *argv[1:]]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["GIT_TERMINAL_PROMPT"] = "0"

        started = time.monotonic()
        try:
            completed = subprocess.run(
                exec_argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                shell=False,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolExecutionError(
                f"Command '{' '.join(argv)}' timed out after {timeout_seconds:.1f}s."
            ) from exc
        except OSError as exc:
            raise ToolExecutionError(f"Failed to execute '{argv[0]}': {exc}") from exc

        elapsed_ms = int((time.monotonic() - started) * 1000)
        stdout, out_trunc = _truncate_text(completed.stdout or "")
        stderr, err_trunc = _truncate_text(completed.stderr or "")
        return CommandRunResult(
            argv=tuple(argv),
            cwd=str(cwd),
            exit_code=int(completed.returncode),
            stdout=stdout,
            stderr=stderr,
            duration_ms=elapsed_ms,
            truncated=out_trunc or err_trunc,
        )


def _resolve_working_directory(
    raw_dir: str | None,
    approved_dirs: tuple[Path, ...],
) -> Path:
    if not approved_dirs:
        raise ToolExecutionError("No approved directories are configured for developer tools.")
    cleaned_dir = raw_dir.strip() if raw_dir is not None else ""
    if cleaned_dir and cleaned_dir not in {".", "./", ".\\"}:
        resolved = resolve_approved_path(cleaned_dir, approved_dirs, must_exist=True)
    else:
        cwd = Path.cwd()
        if is_path_within_approved_roots(cwd, approved_dirs):
            resolved = resolve_approved_path(str(cwd), approved_dirs, must_exist=True)
        else:
            resolved = resolve_approved_path(str(approved_dirs[0]), approved_dirs, must_exist=True)
    if not resolved.is_dir():
        raise ToolExecutionError(f"Working directory '{resolved}' is not a directory.")
    return resolved


def parse_pytest_output(stdout: str, stderr: str) -> tuple[dict[str, int], tuple[str, ...], str]:
    """Extract pass/fail/error/skip counts, failed node IDs, and concise traceback excerpt."""
    combined = (stdout + "\n" + stderr).strip()
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for key, pattern in (
        ("passed", r"(\d+)\s+passed"),
        ("failed", r"(\d+)\s+failed"),
        ("errors", r"(\d+)\s+errors?"),
        ("skipped", r"(\d+)\s+skipped"),
    ):
        matches = re.findall(pattern, combined)
        if matches:
            counts[key] = int(matches[-1])

    failed_tests: list[str] = []
    for line in combined.splitlines():
        m = re.match(r"^(?:FAILED|ERROR)\s+([^\s]+)", line.strip())
        if m:
            node = m.group(1)
            if node not in failed_tests:
                failed_tests.append(node)

    tb_lines = [
        line
        for line in combined.splitlines()
        if line.startswith(("E   ", "FAILED ", "ERROR ", "___"))
        or "AssertionError" in line
        or "Error:" in line
    ]
    excerpt = "\n".join(tb_lines[:40])
    return counts, tuple(failed_tests[:25]), excerpt


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class RunValidatedCommandInput(StrictToolModel):
    """Run an allowlisted developer command (argv list, shell=False) in an approved directory."""

    command: tuple[str, ...] = Field(
        min_length=1,
        max_length=32,
        description=(
            "Executable and arguments as a list, e.g. ['uv', 'run', 'ruff', 'check', 'src']."
        ),
    )
    directory: str | None = Field(default=None, min_length=1, max_length=600)
    timeout_seconds: float = Field(default=30.0, gt=0.5, le=120.0)


class RunValidatedCommandOutput(StrictToolModel):
    command: tuple[str, ...]
    directory: str
    exit_code: int
    succeeded: bool
    stdout: str
    stderr: str
    duration_ms: int = Field(ge=0)
    truncated: bool = False


class GitInspectRepoInput(StrictToolModel):
    """Read-only inspection of Git branch, working tree status, recent commits, and diff."""

    directory: str | None = Field(default=None, min_length=1, max_length=600)
    diff_mode: DiffMode = "stat"
    log_count: int = Field(default=5, ge=0, le=20)


class GitInspectRepoOutput(StrictToolModel):
    directory: str
    branch: str
    head_sha: str
    is_clean: bool
    staged_files: tuple[str, ...] = ()
    unstaged_files: tuple[str, ...] = ()
    untracked_files: tuple[str, ...] = ()
    recent_commits: tuple[str, ...] = ()
    diff_output: str = ""
    truncated: bool = False


class GitWorkflowActionInput(StrictToolModel):
    """Execute routine non-destructive Git actions (stage, commit, branch, stash, sync)."""

    action: GitWorkflowOp
    directory: str | None = Field(default=None, min_length=1, max_length=600)
    paths: tuple[str, ...] = Field(default=(), max_length=50)
    stage_all: bool = False
    message: str | None = Field(default=None, min_length=1, max_length=500)
    branch_name: str | None = Field(default=None, min_length=1, max_length=120)
    create_branch: bool = False
    remote: str = Field(default="origin", min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_git_workflow_args(self) -> GitWorkflowActionInput:
        if self.action == "commit" and not self.message:
            raise ValueError("action='commit' requires a commit 'message'.")
        if self.action == "switch_branch" and not self.branch_name:
            raise ValueError("action='switch_branch' requires 'branch_name'.")
        if self.action == "stage" and not self.paths and not self.stage_all:
            raise ValueError("action='stage' requires 'paths' or stage_all=True.")
        return self


class GitWorkflowActionOutput(StrictToolModel):
    action: GitWorkflowOp
    directory: str
    exit_code: int
    succeeded: bool
    stdout: str
    stderr: str
    skipped_sensitive_files: tuple[str, ...] = ()


class GitDestructiveActionInput(StrictToolModel):
    """High-risk Git actions gated under DESTRUCTIVE policy tier."""

    action: GitDestructiveOp
    directory: str | None = Field(default=None, min_length=1, max_length=600)
    target_ref: str | None = Field(default=None, min_length=1, max_length=120)
    branch_name: str | None = Field(default=None, min_length=1, max_length=120)
    remote: str = Field(default="origin", min_length=1, max_length=64)
    force: bool = False
    dry_run: bool = False

    @model_validator(mode="after")
    def validate_destructive_args(self) -> GitDestructiveActionInput:
        if self.action == "reset_hard" and not self.target_ref:
            raise ValueError("action='reset_hard' requires explicit 'target_ref' (e.g., 'HEAD').")
        if self.action in ("delete_branch", "force_push") and not self.branch_name:
            raise ValueError(f"action='{self.action}' requires explicit 'branch_name'.")
        return self


class GitDestructiveActionOutput(StrictToolModel):
    action: GitDestructiveOp
    directory: str
    exit_code: int
    succeeded: bool
    stdout: str
    stderr: str


class RunTestsAndLintInput(StrictToolModel):
    """Run pytest or ruff inside an approved directory with structured failure parsing."""

    runner: TestLintKind = "pytest"
    directory: str | None = Field(default=None, min_length=1, max_length=600)
    targets: tuple[str, ...] = Field(default=(), max_length=20)
    keyword_expr: str | None = Field(default=None, min_length=1, max_length=120)
    timeout_seconds: float = Field(default=60.0, gt=1.0, le=180.0)


class RunTestsAndLintOutput(StrictToolModel):
    runner: TestLintKind
    directory: str
    exit_code: int
    succeeded: bool
    passed_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    error_count: int = Field(default=0, ge=0)
    skipped_count: int = Field(default=0, ge=0)
    failed_tests: tuple[str, ...] = ()
    traceback_excerpt: str = ""
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = Field(ge=0)
    truncated: bool = False


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class RunValidatedCommandTool(BaseTool[RunValidatedCommandInput, RunValidatedCommandOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: DevOpsBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="run_validated_command",
            description=(
                "Run an allowlisted developer command (python, uv, pytest, ruff, git, npm, etc.) "
                "without shell expansion inside an approved directory."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=125.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RunValidatedCommandInput]:
        return RunValidatedCommandInput

    @property
    def output_model(self) -> type[RunValidatedCommandOutput]:
        return RunValidatedCommandOutput

    def _run_sync(self, params: RunValidatedCommandInput) -> RunValidatedCommandOutput:
        cwd = _resolve_working_directory(params.directory, self._approved_dirs)
        argv = _validate_dev_argv(params.command)
        res = self._backend.run_process(argv, cwd=cwd, timeout_seconds=params.timeout_seconds)
        return RunValidatedCommandOutput(
            command=res.argv,
            directory=res.cwd,
            exit_code=res.exit_code,
            succeeded=(res.exit_code == 0),
            stdout=res.stdout,
            stderr=res.stderr,
            duration_ms=res.duration_ms,
            truncated=res.truncated,
        )

    async def execute(self, params: RunValidatedCommandInput) -> RunValidatedCommandOutput:
        return await asyncio.to_thread(self._run_sync, params)


class GitInspectRepoTool(BaseTool[GitInspectRepoInput, GitInspectRepoOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: DevOpsBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="git_inspect_repo",
            description=(
                "Read-only Git repository inspection: current branch, HEAD SHA, staged/unstaged/"
                "untracked files, recent commits, and diff."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GitInspectRepoInput]:
        return GitInspectRepoInput

    @property
    def output_model(self) -> type[GitInspectRepoOutput]:
        return GitInspectRepoOutput

    def _run_sync(self, params: GitInspectRepoInput) -> GitInspectRepoOutput:
        cwd = _resolve_working_directory(params.directory, self._approved_dirs)
        st = self._backend.run_process(
            ("git", "status", "--porcelain=v1", "-b"),
            cwd=cwd,
            timeout_seconds=10.0,
        )
        if st.exit_code != 0:
            raise ToolExecutionError(f"git status failed in '{cwd}': {st.stderr or st.stdout}")

        branch = "HEAD"
        staged: list[str] = []
        unstaged: list[str] = []
        untracked: list[str] = []

        for line in st.stdout.splitlines():
            if line.startswith("## "):
                branch = line[3:].split("...", 1)[0].strip()
                continue
            if len(line) < 4:
                continue
            idx_flag, wt_flag, path_part = line[0], line[1], line[3:].strip()
            if idx_flag == "?" and wt_flag == "?":
                untracked.append(path_part)
            else:
                if idx_flag != " ":
                    staged.append(path_part)
                if wt_flag != " ":
                    unstaged.append(path_part)

        head_res = self._backend.run_process(
            ("git", "rev-parse", "--short", "HEAD"),
            cwd=cwd,
            timeout_seconds=5.0,
        )
        head_sha = head_res.stdout.strip() if head_res.exit_code == 0 else "unborn"

        commits: tuple[str, ...] = ()
        if params.log_count > 0:
            log_res = self._backend.run_process(
                ("git", "log", f"-n{params.log_count}", "--oneline"),
                cwd=cwd,
                timeout_seconds=8.0,
            )
            if log_res.exit_code == 0:
                commits = tuple(ln.strip() for ln in log_res.stdout.splitlines() if ln.strip())

        diff_output = ""
        truncated = st.truncated
        if params.diff_mode != "none":
            diff_argv: tuple[str, ...]
            if params.diff_mode == "stat":
                diff_argv = ("git", "diff", "--stat")
            elif params.diff_mode == "staged":
                diff_argv = ("git", "diff", "--cached")
            else:
                diff_argv = ("git", "diff")
            diff_res = self._backend.run_process(diff_argv, cwd=cwd, timeout_seconds=10.0)
            diff_output = diff_res.stdout
            truncated = truncated or diff_res.truncated

        return GitInspectRepoOutput(
            directory=str(cwd),
            branch=branch,
            head_sha=head_sha,
            is_clean=not (staged or unstaged or untracked),
            staged_files=tuple(staged),
            unstaged_files=tuple(unstaged),
            untracked_files=tuple(untracked),
            recent_commits=commits,
            diff_output=diff_output,
            truncated=truncated,
        )

    async def execute(self, params: GitInspectRepoInput) -> GitInspectRepoOutput:
        return await asyncio.to_thread(self._run_sync, params)


class GitWorkflowActionTool(BaseTool[GitWorkflowActionInput, GitWorkflowActionOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: DevOpsBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="git_workflow_action",
            description=(
                "Execute routine non-destructive Git actions (stage, unstage, commit, "
                "switch_branch, stash, stash_pop, pull_ff_only, push) with secret-file safeguards."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=35.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GitWorkflowActionInput]:
        return GitWorkflowActionInput

    @property
    def output_model(self) -> type[GitWorkflowActionOutput]:
        return GitWorkflowActionOutput

    def _run_sync(self, params: GitWorkflowActionInput) -> GitWorkflowActionOutput:
        cwd = _resolve_working_directory(params.directory, self._approved_dirs)
        skipped_sensitive: list[str] = []

        if params.action == "stage":
            if params.stage_all:
                st = self._backend.run_process(
                    ("git", "status", "--porcelain=v1"),
                    cwd=cwd,
                    timeout_seconds=10.0,
                )
                candidates: list[str] = []
                for line in st.stdout.splitlines():
                    if len(line) < 4:
                        continue
                    rel = line[3:].strip().split(" -> ")[-1]
                    if _is_sensitive_filename(rel):
                        skipped_sensitive.append(rel)
                    else:
                        candidates.append(rel)
                if not candidates:
                    return GitWorkflowActionOutput(
                        action=params.action,
                        directory=str(cwd),
                        exit_code=0,
                        succeeded=True,
                        stdout="No non-sensitive modified files to stage.",
                        stderr="",
                        skipped_sensitive_files=tuple(skipped_sensitive),
                    )
                argv: tuple[str, ...] = ("git", "add", "--", *candidates)
            else:
                safe_paths = []
                for p in params.paths:
                    if _is_sensitive_filename(p):
                        skipped_sensitive.append(p)
                    else:
                        safe_paths.append(p)
                if not safe_paths:
                    raise ToolExecutionError(
                        f"Refused to stage sensitive secret file(s): {', '.join(skipped_sensitive)}"
                    )
                argv = ("git", "add", "--", *safe_paths)
        elif params.action == "unstage":
            argv = (
                ("git", "reset", "HEAD", "--", *params.paths)
                if params.paths
                else ("git", "reset", "HEAD")
            )
        elif params.action == "commit":
            if not (params.message is not None):
                raise ToolExecutionError("Invariant failed: params.message is not None")
            argv = ("git", "commit", "-m", params.message)
        elif params.action == "switch_branch":
            if not (params.branch_name is not None):
                raise ToolExecutionError("Invariant failed: params.branch_name is not None")
            if params.branch_name.startswith("-"):
                raise ToolExecutionError("Invalid branch name.")
            argv = (
                ("git", "checkout", "-b", params.branch_name)
                if params.create_branch
                else ("git", "checkout", params.branch_name)
            )
        elif params.action == "stash":
            argv = (
                ("git", "stash", "push", "-m", params.message)
                if params.message
                else ("git", "stash", "push")
            )
        elif params.action == "stash_pop":
            argv = ("git", "stash", "pop")
        elif params.action == "pull_ff_only":
            argv = ("git", "pull", "--ff-only", params.remote)
        elif params.action == "push":
            argv = (
                ("git", "push", params.remote, params.branch_name)
                if params.branch_name
                else ("git", "push", params.remote)
            )
        else:
            raise ToolExecutionError(f"Unsupported Git workflow action: {params.action}")

        res = self._backend.run_process(argv, cwd=cwd, timeout_seconds=30.0)
        return GitWorkflowActionOutput(
            action=params.action,
            directory=str(cwd),
            exit_code=res.exit_code,
            succeeded=(res.exit_code == 0),
            stdout=res.stdout,
            stderr=res.stderr,
            skipped_sensitive_files=tuple(skipped_sensitive),
        )

    async def execute(self, params: GitWorkflowActionInput) -> GitWorkflowActionOutput:
        return await asyncio.to_thread(self._run_sync, params)


class GitDestructiveActionTool(BaseTool[GitDestructiveActionInput, GitDestructiveActionOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: DevOpsBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="git_destructive_action",
            description=(
                "High-risk destructive Git operations (reset_hard, delete_branch, force_push, "
                "clean_untracked) gated under DESTRUCTIVE policy tier."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.DESTRUCTIVE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=35.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GitDestructiveActionInput]:
        return GitDestructiveActionInput

    @property
    def output_model(self) -> type[GitDestructiveActionOutput]:
        return GitDestructiveActionOutput

    def _run_sync(self, params: GitDestructiveActionInput) -> GitDestructiveActionOutput:
        cwd = _resolve_working_directory(params.directory, self._approved_dirs)
        if params.action == "reset_hard":
            if not (params.target_ref is not None):
                raise ToolExecutionError("Invariant failed: params.target_ref is not None")
            if params.target_ref.startswith("-"):
                raise ToolExecutionError("Invalid target_ref.")
            argv: tuple[str, ...] = ("git", "reset", "--hard", params.target_ref)
        elif params.action == "delete_branch":
            if not (params.branch_name is not None):
                raise ToolExecutionError("Invariant failed: params.branch_name is not None")
            if params.branch_name.lower() in {"main", "master"} and not params.force:
                raise ToolExecutionError(
                    f"Refusing to delete protected branch '{params.branch_name}' "
                    "without force=True."
                )
            flag = "-D" if params.force else "-d"
            argv = ("git", "branch", flag, params.branch_name)
        elif params.action == "force_push":
            if not (params.branch_name is not None):
                raise ToolExecutionError("Invariant failed: params.branch_name is not None")
            argv = ("git", "push", "--force-with-lease", params.remote, params.branch_name)
        elif params.action == "clean_untracked":
            argv = ("git", "clean", "-nd") if params.dry_run else ("git", "clean", "-fd")
        else:
            raise ToolExecutionError(f"Unsupported destructive Git action: {params.action}")

        res = self._backend.run_process(argv, cwd=cwd, timeout_seconds=30.0)
        return GitDestructiveActionOutput(
            action=params.action,
            directory=str(cwd),
            exit_code=res.exit_code,
            succeeded=(res.exit_code == 0),
            stdout=res.stdout,
            stderr=res.stderr,
        )

    async def execute(self, params: GitDestructiveActionInput) -> GitDestructiveActionOutput:
        return await asyncio.to_thread(self._run_sync, params)


class RunTestsAndLintTool(BaseTool[RunTestsAndLintInput, RunTestsAndLintOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: DevOpsBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="run_tests_and_lint",
            description=(
                "Run pytest, ruff check, or ruff format check in an approved project directory "
                "and return structured test counts, failed test IDs, and traceback excerpts."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=185.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RunTestsAndLintInput]:
        return RunTestsAndLintInput

    @property
    def output_model(self) -> type[RunTestsAndLintOutput]:
        return RunTestsAndLintOutput

    def _run_sync(self, params: RunTestsAndLintInput) -> RunTestsAndLintOutput:
        cwd = _resolve_working_directory(params.directory, self._approved_dirs)
        for target in params.targets:
            if target.startswith("-"):
                raise ToolExecutionError(f"Target path '{target}' cannot start with '-'.")

        if params.runner == "pytest":
            argv: list[str] = ["pytest", "--tb=short", "-q"]
            if params.keyword_expr:
                argv.extend(["-k", params.keyword_expr])
            argv.extend(params.targets)
        elif params.runner == "ruff_check":
            argv = ["ruff", "check", *(params.targets or (".",))]
        else:
            argv = ["ruff", "format", "--check", *(params.targets or (".",))]

        res = self._backend.run_process(argv, cwd=cwd, timeout_seconds=params.timeout_seconds)
        if params.runner == "pytest":
            counts, failed_tests, excerpt = parse_pytest_output(res.stdout, res.stderr)
        else:
            counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
            failed_tests = ()
            excerpt = res.stdout[:2000] if res.exit_code != 0 else ""

        return RunTestsAndLintOutput(
            runner=params.runner,
            directory=res.cwd,
            exit_code=res.exit_code,
            succeeded=(res.exit_code == 0),
            passed_count=counts["passed"],
            failed_count=counts["failed"],
            error_count=counts["errors"],
            skipped_count=counts["skipped"],
            failed_tests=failed_tests,
            traceback_excerpt=excerpt,
            stdout=res.stdout,
            stderr=res.stderr,
            duration_ms=res.duration_ms,
            truncated=res.truncated,
        )

    async def execute(self, params: RunTestsAndLintInput) -> RunTestsAndLintOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_dev_ops_tools(
    *,
    approved_directories: Iterable[Path],
    backend: DevOpsBackend | None = None,
) -> tuple[Tool, ...]:
    """Create validated developer shell, Git automation, and pytest/ruff runner tools."""
    active_backend = backend or LocalDevOpsBackend()
    return (
        RunValidatedCommandTool(approved_directories, active_backend),
        GitInspectRepoTool(approved_directories, active_backend),
        GitWorkflowActionTool(approved_directories, active_backend),
        GitDestructiveActionTool(approved_directories, active_backend),
        RunTestsAndLintTool(approved_directories, active_backend),
    )
