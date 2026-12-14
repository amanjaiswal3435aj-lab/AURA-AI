"""Extended Section 4 dev tools: workspace/server launcher, local HTTP tester, env/PATH."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.dev_ops import _resolve_working_directory, _validate_dev_argv
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import resolve_approved_path

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_SERVER_EXECUTABLES = frozenset(
    {
        "python",
        "python.exe",
        "uv",
        "uv.exe",
        "uvicorn",
        "uvicorn.exe",
        "npm",
        "npm.cmd",
        "node",
        "node.exe",
    }
)


def _validate_loopback_url(raw_url: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise ToolExecutionError("URL scheme must be 'http' or 'https'.")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ToolExecutionError(
            f"Host '{host}' is blocked: test_local_http_endpoint only permits loopback hosts "
            "(127.0.0.1, localhost, ::1)."
        )
    return parsed


class OpenDevWorkspaceAndServerInput(StrictToolModel):
    """Open repo in VS Code, check virtualenv, and optionally start a dev server (Item 31)."""

    repo_path: str = Field(min_length=1, max_length=600)
    open_in_vscode: bool = True
    server_command: tuple[str, ...] | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description="Optional local server argv (e.g., ['uv', 'run', 'uvicorn', 'app:app']).",
    )


class OpenDevWorkspaceAndServerOutput(StrictToolModel):
    repo_path: str
    venv_detected: bool
    venv_path: str | None = None
    vscode_launched: bool
    server_started: bool
    server_pid: int | None = None
    detail: str


class TestLocalHttpEndpointInput(StrictToolModel):
    """Send an HTTP request to a local loopback endpoint and validate status/JSON (Item 39)."""

    url: str = Field(min_length=8, max_length=500)
    method: Literal["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    json_body: dict[str, Any] | list[Any] | None = None
    expected_status: int | None = Field(default=200, ge=100, le=599)
    required_json_keys: tuple[str, ...] = ()
    timeout_seconds: float = Field(default=10.0, gt=0.2, le=60.0)


class TestLocalHttpEndpointOutput(StrictToolModel):
    url: str
    method: str
    status_code: int
    status_matched: bool
    elapsed_ms: int = Field(ge=0)
    is_json: bool
    missing_json_keys: tuple[str, ...] = ()
    validation_passed: bool
    response_headers: dict[str, str] = Field(default_factory=dict)
    json_payload: Any = None
    body_preview: str = ""


class ManageDevEnvironmentAndPathInput(StrictToolModel):
    """Audit runtimes/PATH or apply gated software/PATH updates (Item 40)."""

    action: Literal[
        "audit",
        "append_user_path",
        "install_winget_package",
        "install_uv_tool",
    ] = "audit"
    target: str | None = Field(
        default=None,
        min_length=1,
        max_length=300,
        description="Directory to append to User PATH, winget package ID, or uv tool name.",
    )


class ManageDevEnvironmentAndPathOutput(StrictToolModel):
    action: str
    succeeded: bool
    detected_tools: dict[str, str | None] = Field(default_factory=dict)
    user_path_entries: tuple[str, ...] = ()
    detail: str


class OpenDevWorkspaceAndServerTool(
    BaseTool[OpenDevWorkspaceAndServerInput, OpenDevWorkspaceAndServerOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="open_dev_workspace_and_server",
            description=(
                "Open an approved repository in VS Code, verify its virtual environment, and "
                "optionally start a local dev server in one step."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[OpenDevWorkspaceAndServerInput]:
        return OpenDevWorkspaceAndServerInput

    @property
    def output_model(self) -> type[OpenDevWorkspaceAndServerOutput]:
        return OpenDevWorkspaceAndServerOutput

    def _run_sync(self, params: OpenDevWorkspaceAndServerInput) -> OpenDevWorkspaceAndServerOutput:
        repo = _resolve_working_directory(params.repo_path, self._approved_dirs)
        venv_candidate = repo / ".venv"
        venv_found = venv_candidate.is_dir()

        vscode_launched = False
        notes: list[str] = []
        if params.open_in_vscode:
            code_bin = shutil.which("code") or shutil.which("code.cmd")
            if code_bin:
                subprocess.Popen(
                    [code_bin, str(repo)],
                    cwd=str(repo),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                vscode_launched = True
                notes.append("Opened workspace in VS Code.")
            else:
                notes.append("VS Code CLI ('code') not found on PATH.")

        server_started = False
        server_pid: int | None = None
        if params.server_command:
            argv = _validate_dev_argv(params.server_command)
            exe_low = Path(argv[0]).name.lower()
            if exe_low not in _ALLOWED_SERVER_EXECUTABLES:
                raise ToolExecutionError(
                    f"Server executable '{argv[0]}' is not in the local dev-server allowlist."
                )
            proc = subprocess.Popen(
                list(argv),
                cwd=str(repo),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            server_started = True
            server_pid = int(proc.pid)
            notes.append(f"Started local dev server (pid={server_pid}).")

        if not notes:
            notes.append("Workspace environment inspected.")

        return OpenDevWorkspaceAndServerOutput(
            repo_path=str(repo),
            venv_detected=venv_found,
            venv_path=str(venv_candidate) if venv_found else None,
            vscode_launched=vscode_launched,
            server_started=server_started,
            server_pid=server_pid,
            detail=" ".join(notes),
        )

    async def execute(
        self,
        params: OpenDevWorkspaceAndServerInput,
    ) -> OpenDevWorkspaceAndServerOutput:
        return await asyncio.to_thread(self._run_sync, params)


class TestLocalHttpEndpointTool(BaseTool[TestLocalHttpEndpointInput, TestLocalHttpEndpointOutput]):
    def __init__(self) -> None:
        self._metadata = ToolMetadata(
            name="test_local_http_endpoint",
            description=(
                "Send an HTTP request to a local loopback API endpoint (localhost / 127.0.0.1) "
                "and validate its status code and JSON payload."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=65.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[TestLocalHttpEndpointInput]:
        return TestLocalHttpEndpointInput

    @property
    def output_model(self) -> type[TestLocalHttpEndpointOutput]:
        return TestLocalHttpEndpointOutput

    def _run_sync(self, params: TestLocalHttpEndpointInput) -> TestLocalHttpEndpointOutput:
        _validate_loopback_url(params.url)
        req_headers = {"Accept": "application/json, text/plain;q=0.9, */*;q=0.8"}
        for k, v in params.headers.items():
            if "\r" in k or "\n" in k or "\r" in v or "\n" in v:
                raise ToolExecutionError("Header names and values must not contain newlines.")
            req_headers[k] = v

        body_bytes: bytes | None = None
        if params.json_body is not None:
            body_bytes = json.dumps(params.json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        req = urllib.request.Request(
            params.url,
            data=body_bytes,
            headers=req_headers,
            method=params.method,
        )
        t0 = time.perf_counter()
        status_code = 0
        resp_headers: dict[str, str] = {}
        raw_bytes = b""
        try:
            with urllib.request.urlopen(req, timeout=params.timeout_seconds) as resp:
                status_code = int(resp.getcode() or 200)
                resp_headers = {str(k): str(v) for k, v in list(resp.headers.items())[:25]}
                raw_bytes = resp.read(262144)
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            if exc.headers:
                resp_headers = {str(k): str(v) for k, v in list(exc.headers.items())[:25]}
            raw_bytes = exc.read(262144) if exc.fp else b""
        except urllib.error.URLError as exc:
            raise ToolExecutionError(f"Local endpoint request failed: {exc.reason}") from exc

        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        text_body = raw_bytes.decode("utf-8", errors="replace")

        is_json = False
        parsed_json: Any = None
        try:
            parsed_json = json.loads(text_body)
            is_json = True
        except json.JSONDecodeError:
            is_json = False

        missing_keys: list[str] = []
        if params.required_json_keys:
            if isinstance(parsed_json, dict):
                missing_keys = [k for k in params.required_json_keys if k not in parsed_json]
            else:
                missing_keys = list(params.required_json_keys)

        status_ok = (params.expected_status is None) or (status_code == params.expected_status)
        passed = status_ok and not missing_keys

        return TestLocalHttpEndpointOutput(
            url=params.url,
            method=params.method,
            status_code=status_code,
            status_matched=status_ok,
            elapsed_ms=elapsed_ms,
            is_json=is_json,
            missing_json_keys=tuple(missing_keys),
            validation_passed=passed,
            response_headers=resp_headers,
            json_payload=parsed_json if is_json else None,
            body_preview=text_body[:2000],
        )

    async def execute(self, params: TestLocalHttpEndpointInput) -> TestLocalHttpEndpointOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageDevEnvironmentAndPathTool(
    BaseTool[ManageDevEnvironmentAndPathInput, ManageDevEnvironmentAndPathOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="manage_dev_environment_and_path",
            description=(
                "Audit developer runtimes and User PATH or apply gated PATH/package updates "
                "(DESTRUCTIVE policy tier)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.DESTRUCTIVE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=120.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageDevEnvironmentAndPathInput]:
        return ManageDevEnvironmentAndPathInput

    @property
    def output_model(self) -> type[ManageDevEnvironmentAndPathOutput]:
        return ManageDevEnvironmentAndPathOutput

    def _run_sync(
        self,
        params: ManageDevEnvironmentAndPathInput,
    ) -> ManageDevEnvironmentAndPathOutput:
        detected = {
            name: shutil.which(name)
            for name in ("python", "uv", "git", "node", "npm", "code", "winget")
        }
        raw_path = os.environ.get("PATH", "")
        entries = tuple(p for p in raw_path.split(os.pathsep) if p)[:40]

        if params.action == "audit":
            return ManageDevEnvironmentAndPathOutput(
                action="audit",
                succeeded=True,
                detected_tools=detected,
                user_path_entries=entries,
                detail="Audited local developer runtimes and PATH entries.",
            )

        if not params.target:
            raise ToolExecutionError(f"'target' is required for action='{params.action}'.")

        if params.action == "append_user_path":
            if os.name != "nt":
                raise ToolExecutionError("User PATH registry update is only supported on Windows.")
            import winreg

            target_dir = resolve_approved_path(params.target, self._approved_dirs, must_exist=True)
            if not target_dir.is_dir():
                raise ToolExecutionError(f"Path '{target_dir}' is not a directory.")
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Environment",
                0,
                winreg.KEY_READ | winreg.KEY_SET_VALUE,
            ) as key:
                try:
                    cur_val, reg_type = winreg.QueryValueEx(key, "Path")
                except FileNotFoundError:
                    cur_val, reg_type = "", winreg.REG_EXPAND_SZ
                parts = [p for p in str(cur_val).split(";") if p]
                if not any(p.lower() == str(target_dir).lower() for p in parts):
                    parts.append(str(target_dir))
                    winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(parts))
            return ManageDevEnvironmentAndPathOutput(
                action="append_user_path",
                succeeded=True,
                detected_tools=detected,
                user_path_entries=tuple(parts),
                detail=f"Added '{target_dir}' to HKCU\\Environment Path.",
            )

        if params.action == "install_winget_package":
            winget_bin = shutil.which("winget")
            if not winget_bin:
                raise ToolExecutionError("winget is not available on this system.")
            res = subprocess.run(
                [
                    winget_bin,
                    "install",
                    "--id",
                    params.target.strip(),
                    "--silent",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                ],
                capture_output=True,
                text=True,
                timeout=110,
                check=False,
            )
            return ManageDevEnvironmentAndPathOutput(
                action="install_winget_package",
                succeeded=(res.returncode == 0),
                detected_tools=detected,
                user_path_entries=entries,
                detail=(res.stdout or res.stderr or f"winget exit={res.returncode}").strip()[:1000],
            )

        uv_bin = shutil.which("uv")
        if not uv_bin:
            raise ToolExecutionError("uv is not available on this system.")
        res = subprocess.run(
            [uv_bin, "tool", "install", params.target.strip()],
            capture_output=True,
            text=True,
            timeout=110,
            check=False,
        )
        return ManageDevEnvironmentAndPathOutput(
            action="install_uv_tool",
            succeeded=(res.returncode == 0),
            detected_tools=detected,
            user_path_entries=entries,
            detail=(res.stdout or res.stderr or f"uv exit={res.returncode}").strip()[:1000],
        )

    async def execute(
        self,
        params: ManageDevEnvironmentAndPathInput,
    ) -> ManageDevEnvironmentAndPathOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_dev_ops_ext_tools(
    *,
    approved_directories: Iterable[Path],
) -> tuple[Tool, ...]:
    """Create Section 4 Pass 2 dev tools: workspace/server, local HTTP tester, env/PATH."""
    return (
        OpenDevWorkspaceAndServerTool(approved_directories),
        TestLocalHttpEndpointTool(),
        ManageDevEnvironmentAndPathTool(approved_directories),
    )
