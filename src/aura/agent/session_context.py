"""Stateful session and window registry for human-like multi-turn automation."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

_FOLLOW_UP_SEARCH_RE = re.compile(
    r"^(?:please\s+)?(?:search(?:\s+for)?|look\s+up|find)\s+(.+)$",
    re.IGNORECASE,
)
_SITE_SEARCH_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("youtube.com", "https://www.youtube.com/results?search_query={q}"),
    ("google.com", "https://www.google.com/search?q={q}"),
    ("github.com", "https://github.com/search?q={q}"),
    ("reddit.com", "https://www.reddit.com/search/?q={q}"),
    ("amazon.in", "https://www.amazon.in/s?k={q}"),
    ("amazon.com", "https://www.amazon.com/s?k={q}"),
)


@dataclass
class BrowserTarget:
    """Active browser window/tab tracked across turns."""

    app_name: str = "chrome.exe"
    hwnd: int | None = None
    pid: int | None = None
    url: str | None = None
    title: str | None = None
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass
class DesktopAppTarget:
    """Active non-browser desktop application tracked across turns."""

    app_name: str
    hwnd: int | None = None
    pid: int | None = None
    title: str | None = None
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass
class SessionContext:
    """Durable per-conversation workspace state for virtual-human continuity."""

    session_id: str
    browser: BrowserTarget | None = None
    active_app: DesktopAppTarget | None = None
    active_project_dir: str | None = None
    last_cwd: str | None = None
    recent_files: list[str] = field(default_factory=list)
    last_intent: str | None = None
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def record_browser_open(
        self,
        *,
        app_name: str,
        url: str,
        title: str | None = None,
        hwnd: int | None = None,
        pid: int | None = None,
    ) -> None:
        """Update the active browser session after opening or navigating."""
        current_hwnd = hwnd if hwnd is not None else (self.browser.hwnd if self.browser else None)
        current_pid = pid if pid is not None else (self.browser.pid if self.browser else None)
        self.browser = BrowserTarget(
            app_name=app_name,
            hwnd=current_hwnd,
            pid=current_pid,
            url=url,
            title=title,
        )
        self.touch("browser_open")

    def record_app_launch(
        self,
        *,
        app_name: str,
        hwnd: int | None = None,
        pid: int | None = None,
        title: str | None = None,
    ) -> None:
        """Update the active desktop application target."""
        self.active_app = DesktopAppTarget(
            app_name=app_name,
            hwnd=hwnd,
            pid=pid,
            title=title,
        )
        self.touch("app_launch")

    def record_file_touch(self, path: str, *, cwd: str | None = None) -> None:
        """Track recently inspected or edited paths without duplicates."""
        normalized = str(Path(path))
        self.recent_files = [p for p in self.recent_files if p != normalized][-19:]
        self.recent_files.append(normalized)
        if cwd is not None:
            self.last_cwd = str(Path(cwd))
        self.touch("file_touch")

    def touch(self, intent: str | None = None) -> None:
        if intent is not None:
            self.last_intent = intent
        self.updated_at = datetime.now(UTC).isoformat()

    def build_followup_browser_action(self, text: str) -> dict[str, Any] | None:
        """Resolve a follow-up command against the active browser session."""
        if self.browser is None or not self.browser.url:
            return None
        cleaned = text.strip()
        match = _FOLLOW_UP_SEARCH_RE.match(cleaned)
        if not match:
            return None
        query = match.group(1).strip(" \t\r\n.,;!?\"'")
        if not query:
            return None
        lowered_url = self.browser.url.lower()
        encoded = quote_plus(query)
        for host, template in _SITE_SEARCH_TEMPLATES:
            if host in lowered_url:
                target_url = template.format(q=encoded)
                return {
                    "tool_name": "launch_application",
                    "app_name": self.browser.app_name,
                    "hwnd": self.browser.hwnd,
                    "url": target_url,
                    "arguments": [target_url],
                    "reuse_existing_window": True,
                }
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> SessionContext:
        browser_raw = payload.get("browser")
        app_raw = payload.get("active_app")
        return cls(
            session_id=str(payload["session_id"]),
            browser=BrowserTarget(**browser_raw) if isinstance(browser_raw, dict) else None,
            active_app=DesktopAppTarget(**app_raw) if isinstance(app_raw, dict) else None,
            active_project_dir=payload.get("active_project_dir"),
            last_cwd=payload.get("last_cwd"),
            recent_files=list(payload.get("recent_files") or []),
            last_intent=payload.get("last_intent"),
            updated_at=str(payload.get("updated_at") or datetime.now(UTC).isoformat()),
        )


class SessionRegistry:
    """In-memory + JSON-backed store for active SessionContext records."""

    def __init__(self, storage_dir: Path | None = None) -> None:
        self._storage_dir = storage_dir
        self._sessions: dict[str, SessionContext] = {}
        if self._storage_dir is not None:
            self._storage_dir.mkdir(parents=True, exist_ok=True)

    def _file_for(self, session_id: str) -> Path | None:
        if self._storage_dir is None:
            return None
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", session_id) or "default"
        return self._storage_dir / f"{safe_id}.json"

    def get_or_create(self, session_id: str) -> SessionContext:
        existing = self._sessions.get(session_id)
        if existing is not None:
            return existing
        path = self._file_for(session_id)
        if path is not None and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            ctx = SessionContext.from_dict(data)
        else:
            ctx = SessionContext(session_id=session_id)
        self._sessions[session_id] = ctx
        return ctx

    def save(self, ctx: SessionContext) -> None:
        ctx.touch()
        self._sessions[ctx.session_id] = ctx
        path = self._file_for(ctx.session_id)
        if path is not None:
            path.write_text(json.dumps(ctx.to_dict(), indent=2), encoding="utf-8")
