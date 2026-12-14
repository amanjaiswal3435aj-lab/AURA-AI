"""Unit tests for Section 4 ext tools: workspace/server, local HTTP tester, env/PATH."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.dev_ops_ext import create_dev_ops_ext_tools
from aura.tools.exceptions import ToolExecutionError


class _JsonHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        payload = json.dumps({"status": "ok", "service": "aura-local"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        data = json.loads(raw.decode("utf-8"))
        payload = json.dumps({"received": data}).encode("utf-8")
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        _ = (format, args)


@pytest.mark.asyncio
async def test_local_http_endpoint_validator() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _JsonHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        tools = {t.metadata.name: t for t in create_dev_ops_ext_tools(approved_directories=())}
        http_tool = tools["test_local_http_endpoint"]

        ok_res = await http_tool.execute(
            http_tool.input_model(
                url=f"http://127.0.0.1:{port}/health",
                expected_status=200,
                required_json_keys=("status", "service"),
            )
        )
        assert ok_res.validation_passed is True
        assert ok_res.json_payload == {"status": "ok", "service": "aura-local"}

        post_res = await http_tool.execute(
            http_tool.input_model(
                url=f"http://127.0.0.1:{port}/echo",
                method="POST",
                json_body={"ping": 1},
                expected_status=201,
                required_json_keys=("received",),
            )
        )
        assert post_res.validation_passed is True
        assert post_res.json_payload == {"received": {"ping": 1}}

        with pytest.raises(ToolExecutionError, match="loopback"):
            await http_tool.execute(http_tool.input_model(url="https://example.com/api"))
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_workspace_inspector_env_audit_and_policy(tmp_path: Path) -> None:
    (tmp_path / ".venv").mkdir()
    tools = {t.metadata.name: t for t in create_dev_ops_ext_tools(approved_directories=(tmp_path,))}
    assert len(tools) == 3

    ws = await tools["open_dev_workspace_and_server"].execute(
        tools["open_dev_workspace_and_server"].input_model(
            repo_path=str(tmp_path),
            open_in_vscode=False,
        )
    )
    assert ws.venv_detected is True

    aud = await tools["manage_dev_environment_and_path"].execute(
        tools["manage_dev_environment_and_path"].input_model(action="audit")
    )
    assert aud.succeeded is True and "python" in aud.detected_tools

    strict = PolicyEngine(
        PolicyConfig(
            approved_directories=(tmp_path,),
            allow_destructive_with_approval=False,
        )
    )
    assert (
        strict.evaluate(
            tools["test_local_http_endpoint"].metadata,
            {"url": "http://127.0.0.1:8000/health"},
        ).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        strict.evaluate(
            tools["open_dev_workspace_and_server"].metadata,
            {"repo_path": str(tmp_path)},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        strict.evaluate(
            tools["manage_dev_environment_and_path"].metadata,
            {"action": "audit"},
        ).decision
        is PolicyDecisionKind.DENY
    )
