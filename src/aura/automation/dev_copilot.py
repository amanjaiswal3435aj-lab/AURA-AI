"""Developer & Git copilot plus resource-bounded Python/PowerShell sandbox."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"})
_DIFF_FILE_RE = re.compile(r"^\+\+\+\s+b/(.+)$")
_SYMBOL_RE = re.compile(r"^\+\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
_PYTEST_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|skipped)")
_PYTEST_FAIL_RE = re.compile(r"^FAILED\s+(\S+)", re.MULTILINE)
_TB_FRAME_RE = re.compile(r'File "([^"]+)", line (\d+)')
_TB_ERROR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)):\s*(.+)$")

_SENSITIVE_ENV_TOKENS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")
_DANGEROUS_CODE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bRemove-Item\b[^\n]*-Recurse"),
    re.compile(r"(?i)\bFormat-Volume\b"),
    re.compile(r"(?i)\brm\s+-rf\b"),
    re.compile(r"(?i)\bshutil\.rmtree\s*\("),
    re.compile(r"(?i)\bos\.system\s*\("),
    re.compile(r"(?i)\bdel\s+/[fqs]"),
)


@dataclass(frozen=True, slots=True)
class CodeSearchMatch:
    """Single code search hit within a local repository."""

    path: Path
    line_number: int
    line_text: str


@dataclass(frozen=True, slots=True)
class DiffSummary:
    """Structured summary of a unified git diff."""

    files_changed: list[str]
    additions: int
    deletions: int
    symbols_added: list[str]
    markdown: str


@dataclass(frozen=True, slots=True)
class TestRunSummary:
    """Structured result from invoking pytest."""

    exit_code: int
    passed: int
    failed: int
    skipped: int
    failed_tests: list[str]
    raw_output: str


@dataclass(frozen=True, slots=True)
class TracebackDiagnosis:
    """Parsed error diagnosis from a log or stack trace."""

    error_type: str
    error_message: str
    source_file: str | None = None
    line_number: int | None = None
    hints: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """Captured result from executing code in the local sandbox."""

    language: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_ms: float
    chart_files: list[Path] = field(default_factory=list)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n...[truncated]"


class DeveloperGitCopilot:
    """Code search, PR/diff summaries, commit generation, pytest runner, and log diagnosis."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        command_runner: Callable[[list[str], Path], tuple[int, str, str]] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self._runner = command_runner

    def search_code(
        self,
        query: str,
        *,
        regex: bool = False,
        extensions: Sequence[str] | None = None,
        max_results: int = 50,
    ) -> list[CodeSearchMatch]:
        """Search source files inside repo_root while skipping virtualenvs and caches."""
        if not query.strip():
            raise ValueError("Search query cannot be empty.")
        pattern = re.compile(query) if regex else None
        ext_filter = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions or ()}

        matches: list[CodeSearchMatch] = []
        for root, dirs, files in os.walk(self.repo_root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            for fname in sorted(files):
                fpath = Path(root) / fname
                if ext_filter and fpath.suffix.lower() not in ext_filter:
                    continue
                try:
                    content = fpath.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    logger.debug("Skipping unreadable file %s: %s", fpath, exc)
                    continue
                for line_no, line in enumerate(content.splitlines(), start=1):
                    hit = bool(pattern.search(line)) if pattern else (query in line)
                    if hit:
                        matches.append(
                            CodeSearchMatch(
                                path=fpath.relative_to(self.repo_root),
                                line_number=line_no,
                                line_text=line.strip(),
                            )
                        )
                        if len(matches) >= max_results:
                            return matches
        return matches

    def summarize_diff(self, diff_text: str) -> DiffSummary:
        """Summarize unified git diff into files changed, line stats, symbols, and Markdown."""
        files: list[str] = []
        symbols: list[str] = []
        additions = 0
        deletions = 0

        for line in diff_text.splitlines():
            file_match = _DIFF_FILE_RE.match(line)
            if file_match:
                fname = file_match.group(1).strip()
                if fname not in files:
                    files.append(fname)
                continue
            if line.startswith("+") and not line.startswith("+++"):
                additions += 1
                sym_match = _SYMBOL_RE.match(line)
                if sym_match and sym_match.group(1) not in symbols:
                    symbols.append(sym_match.group(1))
            elif line.startswith("-") and not line.startswith("---"):
                deletions += 1

        md_lines = [
            "## Diff Summary",
            f"- **Files changed:** {len(files)}",
            f"- **Lines:** +{additions} / -{deletions}",
        ]
        if symbols:
            md_lines.append(f"- **Symbols touched:** {', '.join(symbols)}")
        if files:
            md_lines.append("- **Modified paths:** " + ", ".join(files))

        return DiffSummary(
            files_changed=files,
            additions=additions,
            deletions=deletions,
            symbols_added=symbols,
            markdown="\n".join(md_lines),
        )

    def suggest_commit_message(self, diff_text: str) -> str:
        """Generate a Conventional Commit message from unified diff contents."""
        summary = self.summarize_diff(diff_text)
        if not summary.files_changed:
            return "chore: update workspace"

        lower_diff = diff_text.lower()
        if all("test" in f.lower() for f in summary.files_changed):
            commit_type = "test"
        elif all(f.lower().endswith(".md") for f in summary.files_changed):
            commit_type = "docs"
        elif re.search(r"(?<![a-z])(?:fix|bug|error|raise|fallback)(?![a-z])", lower_diff):
            commit_type = "fix"
        else:
            commit_type = "feat"

        first_parts = Path(summary.files_changed[0]).parts
        scope = first_parts[-2] if len(first_parts) >= 2 else first_parts[0]
        scope_clean = re.sub(r"[^a-z0-9_-]+", "", scope.lower()) or "core"
        if len(summary.files_changed) == 1:
            target = Path(summary.files_changed[0]).stem
            return f"{commit_type}({scope_clean}): update {target}"
        return f"{commit_type}({scope_clean}): update {len(summary.files_changed)} files"

    def run_tests(
        self,
        target: str = "tests/unit",
        *,
        extra_args: Sequence[str] = (),
    ) -> TestRunSummary:
        """Run pytest against the target path and parse pass/fail/skip metrics."""
        cmd = [sys.executable, "-B", "-m", "pytest", target, *extra_args]
        if self._runner is not None:
            code, out, err = self._runner(cmd, self.repo_root)
        else:
            proc = subprocess.run(
                cmd,
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                timeout=300,
            )
            code, out, err = proc.returncode, proc.stdout, proc.stderr

        combined = f"{out}\n{err}".strip()
        counts = {"passed": 0, "failed": 0, "skipped": 0}
        for match in _PYTEST_COUNT_RE.finditer(combined):
            counts[match.group(2)] = int(match.group(1))
        failed_tests = _PYTEST_FAIL_RE.findall(combined)

        return TestRunSummary(
            exit_code=code,
            passed=counts["passed"],
            failed=counts["failed"],
            skipped=counts["skipped"],
            failed_tests=failed_tests,
            raw_output=combined,
        )

    def diagnose_traceback(self, log_text: str) -> TracebackDiagnosis:
        """Extract exception details, deepest file/line frame, and fix hints from logs."""
        frames = _TB_FRAME_RE.findall(log_text)
        source_file: str | None = None
        line_number: int | None = None
        if frames:
            source_file, line_str = frames[-1]
            line_number = int(line_str)

        error_type = "UnknownError"
        error_message = "No explicit exception line found."
        for line in reversed(log_text.splitlines()):
            match = _TB_ERROR_RE.match(line.strip())
            if match:
                error_type, error_message = match.group(1), match.group(2).strip()
                break

        hint_map: dict[str, list[str]] = {
            "ModuleNotFoundError": [
                "Verify the dependency is installed in the active uv virtual environment.",
                "Check module import path spelling and package __init__.py files.",
            ],
            "TypeError": [
                "Inspect function call arguments and property vs. method access.",
                "Check whether a callable or None value was passed unexpectedly.",
            ],
            "KeyError": [
                "Use dict.get() with a safe fallback or validate required payload keys.",
            ],
            "FileNotFoundError": [
                "Confirm the file path exists and resolve relative paths against repo root.",
            ],
            "PermissionError": [
                "Verify the target path is inside approved roots and not locked by another app.",
            ],
        }
        hints = hint_map.get(
            error_type,
            ["Inspect the deepest stack frame and add a targeted regression test."],
        )
        return TracebackDiagnosis(
            error_type=error_type,
            error_message=error_message,
            source_file=source_file,
            line_number=line_number,
            hints=hints,
        )


class SandboxedCodeRunner:
    """Executes Python or PowerShell snippets with safety checks, timeouts, and chart capture."""

    def __init__(
        self,
        *,
        timeout_sec: float = 10.0,
        max_output_bytes: int = 32768,
        chart_output_dir: str | Path | None = None,
    ) -> None:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive.")
        if max_output_bytes < 256:
            raise ValueError("max_output_bytes must be at least 256.")
        self.timeout_sec = timeout_sec
        self.max_output_bytes = max_output_bytes
        self._chart_output_dir = Path(chart_output_dir).resolve() if chart_output_dir else None

    def _validate_code(self, code: str) -> None:
        if not code.strip():
            raise ValueError("Code snippet cannot be empty.")
        for pattern in _DANGEROUS_CODE_PATTERNS:
            if pattern.search(code):
                raise PermissionError(
                    f"Blocked potentially destructive command matching: {pattern.pattern}"
                )

    def _sanitized_env(self, chart_dir: Path) -> dict[str, str]:
        safe_env: dict[str, str] = {}
        for key, value in os.environ.items():
            upper = key.upper()
            if any(tok in upper for tok in _SENSITIVE_ENV_TOKENS):
                continue
            safe_env[key] = value
        safe_env["AURA_CHART_DIR"] = str(chart_dir)
        safe_env["PYTHONIOENCODING"] = "utf-8"
        return safe_env

    def run(self, code: str, *, language: str = "python") -> SandboxResult:
        """Run Python or PowerShell in an isolated workspace and capture outputs/charts."""
        self._validate_code(code)
        lang = language.strip().lower()
        if lang not in ("python", "powershell"):
            raise ValueError("Supported sandbox languages are 'python' and 'powershell'.")

        with tempfile.TemporaryDirectory(prefix="aura_sandbox_") as tmp_dir:
            work_dir = Path(tmp_dir)
            chart_dir = self._chart_output_dir or (work_dir / "charts")
            chart_dir.mkdir(parents=True, exist_ok=True)
            before_charts = {p.resolve() for p in chart_dir.glob("*") if p.is_file()}

            if lang == "python":
                script_path = work_dir / "snippet.py"
                script_path.write_text(code, encoding="utf-8")
                cmd = [sys.executable, "-I", str(script_path)]
            else:
                script_path = work_dir / "snippet.ps1"
                script_path.write_text(code, encoding="utf-8")
                cmd = [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                ]

            start = time.perf_counter()
            timed_out = False
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=work_dir,
                    env=self._sanitized_env(chart_dir),
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_sec,
                )
                exit_code = proc.returncode
                stdout = _truncate_utf8(proc.stdout, self.max_output_bytes)
                stderr = _truncate_utf8(proc.stderr, self.max_output_bytes)
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                exit_code = -1
                raw_out = (
                    exc.stdout.decode("utf-8", errors="replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or "")
                )
                raw_err = (
                    exc.stderr.decode("utf-8", errors="replace")
                    if isinstance(exc.stderr, bytes)
                    else (exc.stderr or "")
                )
                stdout = _truncate_utf8(raw_out, self.max_output_bytes)
                stderr = _truncate_utf8(
                    f"{raw_err}\nExecution timed out after {self.timeout_sec}s.".strip(),
                    self.max_output_bytes,
                )

            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
            new_charts = sorted(
                p.resolve()
                for p in chart_dir.glob("*")
                if p.is_file()
                and p.suffix.lower() in (".png", ".svg")
                and p.resolve() not in before_charts
            )
            return SandboxResult(
                language=lang,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                timed_out=timed_out,
                duration_ms=elapsed_ms,
                chart_files=new_charts,
            )
