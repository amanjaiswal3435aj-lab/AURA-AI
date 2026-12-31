"""Official-API provider adapters with strict HTTPS allowlist validation for Phase 13B."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx

from aura.integrations.contracts import (
    IntegrationActionKind,
    IntegrationActionRequest,
    IntegrationProviderId,
    IntegrationScopePolicy,
)


def _has_unsafe_path_segments(raw_path: str) -> bool:
    """Detect dot-segment traversal or encoded slash/backslash smuggling in URL paths."""
    if "\\" in raw_path:
        return True
    lowered = raw_path.lower()
    if "%2f" in lowered or "%5c" in lowered or "%00" in lowered:
        return True
    for candidate in (raw_path, unquote(raw_path)):
        if "\\" in candidate or "\x00" in candidate:
            return True
        segments = candidate.split("/")
        if any(seg in (".", "..") for seg in segments):
            return True
    return False


def _matches_allowlist_prefix(parsed_url: Any, prefix: str) -> bool:
    """Match HTTPS scheme, exact hostname, port, and strict path-segment boundary."""
    p_prefix = urlparse(prefix)
    if p_prefix.scheme.lower() != "https" or not p_prefix.hostname:
        return False
    if parsed_url.hostname.lower() != p_prefix.hostname.lower():
        return False
    url_port = parsed_url.port or 443
    prefix_port = p_prefix.port or 443
    if url_port != prefix_port:
        return False
    u_path = parsed_url.path or "/"
    p_path = p_prefix.path or "/"
    if p_path.endswith("/"):
        return u_path.startswith(p_path)
    return u_path == p_path or u_path.startswith(f"{p_path}/")


def validate_official_endpoint(url: str, policy: IntegrationScopePolicy) -> str:
    """Ensure every outbound API URL uses HTTPS and matches the provider's official allowlist."""
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url) or "\\" in url:
        raise ValueError(f"Malformed external integration endpoint URL: {url!r}")
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"External integration endpoint must use HTTPS: {url}")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in URL are forbidden for external integrations.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in external integration endpoint: {url}") from exc
    if port not in (None, 443):
        raise ValueError(f"Non-standard HTTPS port is forbidden for integrations: {url}")
    if _has_unsafe_path_segments(parsed.path):
        raise ValueError(f"Unsafe path traversal in external integration endpoint: {url}")
    if not policy.endpoint_allowlist:
        raise ValueError(f"No official endpoint allowlist configured for {policy.provider_id}.")
    if not any(_matches_allowlist_prefix(parsed, p) for p in policy.endpoint_allowlist):
        raise ValueError(f"URL '{url}' is outside official allowlist for {policy.display_name}.")
    return url


class OfficialApiHttpClient:
    """Pooled HTTPS client wrapper with redirect blocking and injectable transport."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    @property
    def is_client_open(self) -> bool:
        """Return True when a pooled httpx.AsyncClient is currently open."""
        return self._client is not None and not self._client.is_closed

    def _get_or_create_client(self) -> httpx.AsyncClient:
        running_loop = asyncio.get_running_loop()
        client = self._client
        if client is None or client.is_closed or self._client_loop is not running_loop:
            client = httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=False,
                transport=self._transport,
            )
            self._client = client
            self._client_loop = running_loop
        return client

    async def aclose(self) -> None:
        """Close the pooled httpx.AsyncClient cleanly if open."""
        client = self._client
        self._client = None
        self._client_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def __aenter__(self) -> OfficialApiHttpClient:
        self._get_or_create_client()
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.aclose()

    async def request_json(
        self,
        *,
        method: str,
        url: str,
        policy: IntegrationScopePolicy,
        access_token: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        safe_url = validate_official_endpoint(url, policy)
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "User-Agent": "AURA-AI-Desktop/1.0",
        }
        if extra_headers:
            headers.update(extra_headers)
        client = self._get_or_create_client()
        resp = await client.request(
            method=method,
            url=safe_url,
            params=params,
            json=json_body,
            headers=headers,
        )
        resp.raise_for_status()
        if not resp.content:
            return {"status_code": resp.status_code}
        data = resp.json()
        return data if isinstance(data, dict) else {"items": data}


class ProviderAdapterRegistry:
    """Binds official-API read/draft/create/send operations to ExternalIntegrationManager."""

    def __init__(self, http_client: OfficialApiHttpClient | None = None) -> None:
        self._http = http_client if http_client is not None else OfficialApiHttpClient()

    def bind_all(self, manager: Any) -> None:
        """Register official API handlers for all 7 Phase 13 providers."""
        self._bind_gmail(manager)
        self._bind_google_calendar(manager)
        self._bind_google_contacts(manager)
        self._bind_google_drive(manager)
        self._bind_microsoft_outlook(manager)
        self._bind_microsoft_calendar(manager)
        self._bind_github(manager)

    def _token_for(self, manager: Any, provider_id: IntegrationProviderId) -> str:
        token = manager.resolve_active_token(provider_id)
        if not token:
            raise PermissionError(f"No active OAuth token for {provider_id.value}.")
        return token

    def _bind_gmail(self, manager: Any) -> None:
        pid = IntegrationProviderId.GMAIL

        async def _read(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            query = req.target_resource or "in:inbox"
            data = await self._http.request_json(
                method="GET",
                url="https://gmail.googleapis.com/gmail/v1/users/me/messages",
                policy=policy,
                access_token=self._token_for(manager, pid),
                params={"q": query, "maxResults": 10},
            )
            messages = data.get("messages", [])
            return {
                "provider": pid.value,
                "query": query,
                "count": len(messages),
                "messages": messages,
                "summary": f"Found {len(messages)} Gmail message(s) for '{query}'.",
            }

        async def _draft(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="POST",
                url="https://gmail.googleapis.com/gmail/v1/users/me/drafts",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={
                    "message": {
                        "threadId": req.target_resource,
                        "snippet": req.payload_summary,
                    }
                },
            )
            return {"provider": pid.value, "draft": data, "sent": False}

        async def _send(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="POST",
                url="https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={"raw": req.payload_summary, "to": req.target_resource},
            )
            return {"provider": pid.value, "sent": True, "response": data}

        manager.register_handler(pid, IntegrationActionKind.READ, _read)
        manager.register_handler(pid, IntegrationActionKind.DRAFT, _draft)
        manager.register_handler(pid, IntegrationActionKind.SEND, _send)

    def _bind_google_calendar(self, manager: Any) -> None:
        pid = IntegrationProviderId.GOOGLE_CALENDAR

        async def _read(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            cal_id = quote(req.target_resource or "primary", safe="")
            data = await self._http.request_json(
                method="GET",
                url=f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
                policy=policy,
                access_token=self._token_for(manager, pid),
                params={"singleEvents": "true", "maxResults": 10},
            )
            items = data.get("items", [])
            return {"provider": pid.value, "count": len(items), "events": items}

        async def _create(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            cal_id = quote(req.target_resource or "primary", safe="")
            data = await self._http.request_json(
                method="POST",
                url=f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={"summary": req.payload_summary or "AURA Event"},
            )
            return {"provider": pid.value, "created_event": data}

        manager.register_handler(pid, IntegrationActionKind.READ, _read)
        manager.register_handler(pid, IntegrationActionKind.CREATE, _create)

    def _bind_google_contacts(self, manager: Any) -> None:
        pid = IntegrationProviderId.GOOGLE_CONTACTS

        async def _read(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            query = req.target_resource or ""
            data = await self._http.request_json(
                method="GET",
                url="https://people.googleapis.com/v1/people:searchContacts",
                policy=policy,
                access_token=self._token_for(manager, pid),
                params={"query": query, "readMask": "names,emailAddresses"},
            )
            results = data.get("results", [])
            return {"provider": pid.value, "count": len(results), "contacts": results}

        manager.register_handler(pid, IntegrationActionKind.READ, _read)

    def _bind_google_drive(self, manager: Any) -> None:
        pid = IntegrationProviderId.GOOGLE_DRIVE

        async def _read(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="GET",
                url="https://www.googleapis.com/drive/v3/files",
                policy=policy,
                access_token=self._token_for(manager, pid),
                params={"q": req.target_resource or "trashed = false", "pageSize": 10},
            )
            files = data.get("files", [])
            return {"provider": pid.value, "count": len(files), "files": files}

        async def _create(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="POST",
                url="https://www.googleapis.com/drive/v3/files",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={"name": req.target_resource or "aura-note.txt"},
            )
            return {"provider": pid.value, "created_file": data}

        manager.register_handler(pid, IntegrationActionKind.READ, _read)
        manager.register_handler(pid, IntegrationActionKind.CREATE, _create)

    def _bind_microsoft_outlook(self, manager: Any) -> None:
        pid = IntegrationProviderId.MICROSOFT_OUTLOOK

        async def _read(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="GET",
                url="https://graph.microsoft.com/v1.0/me/messages",
                policy=policy,
                access_token=self._token_for(manager, pid),
                params={"$top": 10},
            )
            msgs = data.get("value", [])
            return {"provider": pid.value, "count": len(msgs), "messages": msgs}

        async def _draft(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="POST",
                url="https://graph.microsoft.com/v1.0/me/messages",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={
                    "subject": req.target_resource or "Draft Reply",
                    "body": {"contentType": "Text", "content": req.payload_summary},
                },
            )
            return {"provider": pid.value, "draft": data, "sent": False}

        async def _send(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            msg_id = quote(req.target_resource or "draft-1", safe="")
            data = await self._http.request_json(
                method="POST",
                url=f"https://graph.microsoft.com/v1.0/me/messages/{msg_id}/send",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={},
            )
            return {"provider": pid.value, "sent": True, "response": data}

        manager.register_handler(pid, IntegrationActionKind.READ, _read)
        manager.register_handler(pid, IntegrationActionKind.DRAFT, _draft)
        manager.register_handler(pid, IntegrationActionKind.SEND, _send)

    def _bind_microsoft_calendar(self, manager: Any) -> None:
        pid = IntegrationProviderId.MICROSOFT_CALENDAR

        async def _read(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="GET",
                url="https://graph.microsoft.com/v1.0/me/events",
                policy=policy,
                access_token=self._token_for(manager, pid),
                params={"$top": 10},
            )
            events = data.get("value", [])
            return {"provider": pid.value, "count": len(events), "events": events}

        async def _create(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            data = await self._http.request_json(
                method="POST",
                url="https://graph.microsoft.com/v1.0/me/events",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={"subject": req.payload_summary or "AURA Event"},
            )
            return {"provider": pid.value, "created_event": data}

        manager.register_handler(pid, IntegrationActionKind.READ, _read)
        manager.register_handler(pid, IntegrationActionKind.CREATE, _create)

    def _bind_github(self, manager: Any) -> None:
        pid = IntegrationProviderId.GITHUB

        async def _read(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            repo = req.target_resource.strip("/")
            if "/" not in repo:
                raise ValueError("GitHub target_resource must be 'owner/repo'.")
            owner, name = repo.split("/", 1)
            safe_repo = f"{quote(owner, safe='')}/{quote(name, safe='')}"
            data = await self._http.request_json(
                method="GET",
                url=f"https://api.github.com/repos/{safe_repo}",
                policy=policy,
                access_token=self._token_for(manager, pid),
                extra_headers={"X-GitHub-Api-Version": "2022-11-28"},
            )
            return {"provider": pid.value, "repository": data}

        async def _create(req: IntegrationActionRequest) -> dict[str, Any]:
            policy = manager.get_policy(pid)
            repo = req.target_resource.strip("/")
            if "/" not in repo:
                raise ValueError("GitHub target_resource must be 'owner/repo'.")
            owner, name = repo.split("/", 1)
            safe_repo = f"{quote(owner, safe='')}/{quote(name, safe='')}"
            data = await self._http.request_json(
                method="POST",
                url=f"https://api.github.com/repos/{safe_repo}/issues",
                policy=policy,
                access_token=self._token_for(manager, pid),
                json_body={"title": req.payload_summary or "AURA Issue"},
                extra_headers={"X-GitHub-Api-Version": "2022-11-28"},
            )
            return {"provider": pid.value, "created_issue": data}

        manager.register_handler(pid, IntegrationActionKind.READ, _read)
        manager.register_handler(pid, IntegrationActionKind.CREATE, _create)
