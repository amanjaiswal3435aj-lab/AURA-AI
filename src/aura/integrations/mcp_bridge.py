"""Model Context Protocol (MCP) client and server bridge for AURA AI."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class McpBridgeError(RuntimeError):
    """Raised when an MCP tool or server operation fails."""


@dataclass(frozen=True, slots=True)
class McpToolDefinition:
    """Schema and metadata for a tool exposed over MCP."""

    name: str
    description: str
    server_name: str
    requires_approval: bool = False
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object"})


class McpServerProtocol(Protocol):
    """Structural interface shared by in-process and stdio MCP servers."""

    server_name: str

    def list_tools(self) -> list[McpToolDefinition]: ...

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        approved: bool = False,
    ) -> Any: ...


class McpLocalServer:
    """Expose registered callables as MCP tools with optional approval gating."""

    def __init__(self, server_name: str = "aura-local-mcp") -> None:
        self.server_name = server_name
        self._handlers: dict[
            str,
            tuple[McpToolDefinition, Callable[[dict[str, Any]], Awaitable[Any] | Any]],
        ] = {}

    def register_tool(
        self,
        name: str,
        description: str,
        handler: Callable[[dict[str, Any]], Awaitable[Any] | Any],
        *,
        requires_approval: bool = False,
        input_schema: dict[str, Any] | None = None,
    ) -> McpToolDefinition:
        """Register a callable tool on this MCP server."""
        spec = McpToolDefinition(
            name=name,
            description=description,
            server_name=self.server_name,
            requires_approval=requires_approval,
            input_schema=dict(input_schema or {"type": "object"}),
        )
        self._handlers[name] = (spec, handler)
        return spec

    def list_tools(self) -> list[McpToolDefinition]:
        """Return all tools registered on this server."""
        return [spec for spec, _ in self._handlers.values()]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        approved: bool = False,
    ) -> Any:
        """Invoke a registered tool after checking approval requirements."""
        if name not in self._handlers:
            raise McpBridgeError(f"Unknown MCP tool '{name}' on server '{self.server_name}'.")
        spec, handler = self._handlers[name]
        if spec.requires_approval and not approved:
            raise McpBridgeError(f"MCP tool '{name}' requires explicit approval before execution.")
        result = handler(dict(arguments or {}))
        if hasattr(result, "__await__"):
            return await result
        return result


class McpStdioClient:
    """JSON-RPC 2.0 stdio transport client for external MCP server processes."""

    def __init__(
        self,
        server_name: str,
        command: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        approval_required_tools: set[str] | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not command:
            raise McpBridgeError("MCP stdio command must not be empty.")
        self.server_name = server_name
        self.command = list(command)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self._approval_required = set(approval_required_tools or ())
        self.timeout_seconds = max(0.5, timeout_seconds)
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: list[str] = []
        self._next_id = 1
        self._tools_cache: list[McpToolDefinition] = []
        self._lock = asyncio.Lock()

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Continuously drain child stderr into a bounded buffer to prevent pipe deadlocks."""
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_tail.append(text[:500])
                    if len(self._stderr_tail) > 50:
                        del self._stderr_tail[:-50]
        except asyncio.CancelledError, OSError:
            return

    async def start(self) -> None:
        """Spawn the underlying stdio MCP subprocess if not already running."""
        if self._process is not None and self._process.returncode is None:
            return
        if self._process is not None:
            await self.close()
        self._stderr_tail.clear()
        self._process = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd) if self.cwd is not None else None,
            env=self.env,
        )
        if self._process.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(self._process))

    async def _send_rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        async with self._lock:
            await self.start()
            proc = self._process
            if proc is None or proc.stdin is None or proc.stdout is None:
                raise McpBridgeError(f"MCP stdio transport unavailable for '{self.server_name}'.")

            req_id = self._next_id
            self._next_id += 1
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": dict(params or {}),
            }
            raw_line = (json.dumps(payload) + "\n").encode("utf-8")
            try:
                proc.stdin.write(raw_line)
                await proc.stdin.drain()
            except OSError as exc:
                await self.close()
                raise McpBridgeError(
                    f"Failed writing MCP request to '{self.server_name}': {exc}"
                ) from exc

            try:
                line_bytes = await asyncio.wait_for(
                    proc.stdout.readline(),
                    timeout=self.timeout_seconds,
                )
            except TimeoutError as exc:
                await self.close()
                raise McpBridgeError(
                    f"Timed out waiting for MCP response from '{self.server_name}'."
                ) from exc

            if not line_bytes:
                await self.close()
                raise McpBridgeError(f"MCP server '{self.server_name}' closed stdout unexpectedly.")

            try:
                response = json.loads(line_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await self.close()
                raise McpBridgeError(
                    f"Invalid JSON-RPC response from '{self.server_name}': {exc}"
                ) from exc

            if "error" in response and response["error"] is not None:
                err = response["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise McpBridgeError(f"MCP error from '{self.server_name}': {msg}")
            return response.get("result")

    async def initialize(self) -> dict[str, Any]:
        """Perform MCP JSON-RPC initialize handshake."""
        result = await self._send_rpc(
            "initialize",
            {"protocolVersion": "2024-11-05", "clientInfo": {"name": "aura-ai"}},
        )
        return dict(result) if isinstance(result, dict) else {"result": result}

    async def refresh_tools(self) -> list[McpToolDefinition]:
        """Query tools/list over stdio and cache McpToolDefinition records."""
        result = await self._send_rpc("tools/list", {})
        raw_tools = result.get("tools", []) if isinstance(result, dict) else []
        parsed: list[McpToolDefinition] = []
        for entry in raw_tools:
            if not isinstance(entry, dict) or "name" not in entry:
                continue
            tool_name = str(entry["name"])
            requires_approval = tool_name in self._approval_required or bool(
                entry.get("requiresApproval", False)
            )
            schema = entry.get("inputSchema")
            parsed.append(
                McpToolDefinition(
                    name=tool_name,
                    description=str(entry.get("description", "")),
                    server_name=self.server_name,
                    requires_approval=requires_approval,
                    input_schema=dict(schema) if isinstance(schema, dict) else {"type": "object"},
                )
            )
        self._tools_cache = parsed
        return list(parsed)

    def list_tools(self) -> list[McpToolDefinition]:
        """Return cached tools discovered from the stdio MCP server."""
        return list(self._tools_cache)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        approved: bool = False,
    ) -> Any:
        """Invoke a remote stdio MCP tool after enforcing approval rules."""
        if not self._tools_cache:
            await self.refresh_tools()
        by_name = {t.name: t for t in self._tools_cache}
        if name not in by_name:
            raise McpBridgeError(f"Unknown MCP tool '{name}' on server '{self.server_name}'.")
        spec = by_name[name]
        if spec.requires_approval and not approved:
            raise McpBridgeError(f"MCP tool '{name}' requires explicit approval before execution.")
        return await self._send_rpc(
            "tools/call",
            {"name": name, "arguments": dict(arguments or {})},
        )

    async def close(self) -> None:
        """Terminate the stdio MCP subprocess, drain stderr task, and close pipes cleanly."""
        proc = self._process
        self._process = None
        stderr_task = self._stderr_task
        self._stderr_task = None
        if proc is None:
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                try:
                    await stderr_task
                except asyncio.CancelledError:
                    logger.debug("MCP stderr drain task cancelled during close.")
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
                await asyncio.wait_for(proc.stdin.wait_closed(), timeout=1.0)
            except (OSError, TimeoutError) as exc:
                logger.debug("Ignored error closing MCP stdin: %s", exc)
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                logger.debug("MCP process already exited before terminate.")
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    logger.debug("MCP process already exited before kill.")
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    logger.warning(
                        "Timed out waiting for killed MCP process '%s'.",
                        self.server_name,
                    )
        if stderr_task is not None:
            if not stderr_task.done():
                try:
                    await asyncio.wait_for(stderr_task, timeout=1.0)
                except TimeoutError:
                    stderr_task.cancel()
                    try:
                        await stderr_task
                    except asyncio.CancelledError:
                        logger.debug("MCP stderr drain task cancelled after timeout.")
            else:
                try:
                    stderr_task.result()
                except asyncio.CancelledError:
                    logger.debug("MCP stderr drain task was already cancelled.")
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            is_closing = getattr(transport, "is_closing", None)
            if callable(is_closing) and not is_closing():
                transport.close()
            get_pipe = getattr(transport, "get_pipe_transport", None)
            if callable(get_pipe):
                for fd in (0, 1, 2):
                    pipe = get_pipe(fd)
                    if pipe is not None and not pipe.is_closing():
                        pipe.close()
        await asyncio.sleep(0)


class McpClientRegistry:
    """Manage connections to one or more local or remote MCP servers."""

    def __init__(self) -> None:
        self._servers: dict[str, McpServerProtocol] = {}

    def attach_server(self, server: McpServerProtocol) -> None:
        """Attach an MCP server instance by server name."""
        self._servers[server.server_name] = server

    def server_names(self) -> list[str]:
        """List attached MCP server names."""
        return list(self._servers.keys())

    def discover_tools(self, server_name: str | None = None) -> list[McpToolDefinition]:
        """Discover tools across all attached servers or a single named server."""
        if server_name is not None:
            srv = self._servers.get(server_name)
            if srv is None:
                raise McpBridgeError(f"MCP server '{server_name}' is not attached.")
            return srv.list_tools()
        discovered: list[McpToolDefinition] = []
        for srv in self._servers.values():
            discovered.extend(srv.list_tools())
        return discovered

    async def invoke(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        approved: bool = False,
    ) -> Any:
        """Invoke a tool on a named MCP server."""
        srv = self._servers.get(server_name)
        if srv is None:
            raise McpBridgeError(f"MCP server '{server_name}' is not attached.")
        return await srv.call_tool(tool_name, arguments, approved=approved)

    async def close_all(self) -> None:
        """Close any attached MCP servers that manage external transports."""
        for srv in self._servers.values():
            close_fn = getattr(srv, "close", None)
            if callable(close_fn):
                res = close_fn()
                if hasattr(res, "__await__"):
                    await res

    def _ensure_external_registry(self) -> object:
        reg = getattr(self, "_external_registry", None)
        if reg is None:
            from aura.security.external_intake import AuthorizedExternalRegistry

            reg = AuthorizedExternalRegistry()
            self._external_registry = reg
        return reg

    def register_authorized_server(
        self,
        server: object,
        *,
        manifest: object | None = None,
    ) -> None:
        """Validate server authorization before registering on McpClientRegistry."""
        from aura.integrations.mcp_governance import ensure_official_mcp_manifest

        name = getattr(server, "server_name", None)
        if not name:
            raise McpBridgeError("MCP server must define a non-empty server_name.")
        registry = self._ensure_external_registry()
        ensure_official_mcp_manifest(registry, str(name), manifest=manifest)  # type: ignore[arg-type]
        servers = getattr(self, "_servers", None)
        if isinstance(servers, dict):
            servers[str(name)] = server

    def revoke_server(self, server_name: str, *, reason: str = "Revoked by user") -> None:
        """Revoke an MCP server in AuthorizedExternalRegistry so calls fail closed."""
        registry = self._ensure_external_registry()
        registry.revoke(server_name, reason=reason)  # type: ignore[attr-defined]

    async def call_authorized_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, object] | None = None,
        *,
        approved: bool = False,
        requires_approval: bool = False,
    ) -> str:
        """Gate server authorization + approval, then fence external tool output."""
        from aura.integrations.mcp_governance import fence_mcp_tool_output
        from aura.security.external_intake import ExternalIntakeError

        registry = self._ensure_external_registry()
        if not registry.is_authorized(server_name):  # type: ignore[attr-defined]
            raise ExternalIntakeError(
                f"MCP server '{server_name}' is not authorized or has been revoked."
            )
        if requires_approval and not approved:
            raise McpBridgeError(
                f"MCP tool '{tool_name}' on '{server_name}' requires explicit approval."
            )
        servers = getattr(self, "_servers", None)
        server = servers.get(server_name) if isinstance(servers, dict) else None
        if server is None:
            raise McpBridgeError(f"Unknown MCP server '{server_name}'.")
        raw = await server.call_tool(tool_name, arguments or {}, approved=approved)
        return fence_mcp_tool_output(server_name, tool_name, raw)

    def launch_stdio_server(
        self,
        server_name: str,
        command: str,
        args: list[str] | tuple[str, ...] = (),
        *,
        vault: object,
        manifest: object | None = None,
        extra_env: dict[str, str] | None = None,
        audit_logger: object | None = None,
    ) -> object:
        """Build an isolated vault-backed env, redact audit metadata, and register stdio client."""
        from aura.integrations.mcp_env import build_mcp_stdio_env
        from aura.integrations.mcp_governance import ensure_official_mcp_manifest
        from aura.security.hardening import redact_sensitive_values

        registry = self._ensure_external_registry()
        ensure_official_mcp_manifest(registry, server_name, manifest=manifest)  # type: ignore[arg-type]

        env = build_mcp_stdio_env(
            server_name,
            vault=vault,  # type: ignore[arg-type]
            registry=registry,  # type: ignore[arg-type]
            extra_env=extra_env,
        )

        if not isinstance(command, str) or not command.strip():
            raise McpBridgeError("MCP stdio command must not be empty.")

        client_cls = globals().get("McpStdioClient")
        if client_cls is None:
            raise McpBridgeError("McpStdioClient is not defined in mcp_bridge.py.")

        argv = [command, *args]
        client = client_cls(server_name, argv, env=env)

        # Redact env values before writing any launch record to logs/audit.
        safe_metadata = redact_sensitive_values(
            {
                "server_name": server_name,
                "command": command,
                "args": list(args),
                "env": env,
            }
        )
        if audit_logger is not None:
            record_fn = getattr(audit_logger, "record", None)
            if callable(record_fn):
                record_fn("mcp.stdio.launch", safe_metadata)

        servers = getattr(self, "_servers", None)
        if isinstance(servers, dict):
            servers[server_name] = client
        return client
