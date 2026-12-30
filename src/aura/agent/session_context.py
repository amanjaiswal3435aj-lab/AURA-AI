"""Stateful session and window registry for human-like multi-turn automation."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

logger = logging.getLogger(__name__)

_FOLLOW_UP_SEARCH_RE = re.compile(
    r"^(?:please\s+)?(?:search(?:\s+for)?|look\s+up|find)\s+(.+)$",
    re.IGNORECASE,
)
_SITE_SEARCH_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("youtube.com", "https://www.youtube.com/results?search_query={q}"),
    ("google.com", "https://www.google.com/search?q={q}"),
    ("github.com", "https://github.com/search?q={q}"),
    ("wikipedia.org", "https://en.wikipedia.org/w/index.php?search={q}"),
    ("reddit.com", "https://www.reddit.com/search/?q={q}"),
    ("amazon.in", "https://www.amazon.in/s?k={q}"),
    ("amazon.com", "https://www.amazon.com/s?k={q}"),
)


def _clean_followup_query(raw: str) -> str:
    """Trim outer punctuation/quotes while preserving internal apostrophes."""
    cleaned = raw.strip(" \t\r\n.,;!?")
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    return cleaned[:200].strip()


@dataclass
class BrowserTarget:
    """Active browser window/tab tracked across turns."""

    app_name: str = "chrome.exe"
    hwnd: int | None = None
    pid: int | None = None
    url: str | None = None
    title: str | None = None
    last_query: str | None = None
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
    last_search_query: str | None = None
    last_intent: str | None = None
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def active_browser(self) -> BrowserTarget | None:
        return self.browser

    @property
    def active_hwnd(self) -> int | None:
        if self.browser is not None and self.browser.hwnd is not None:
            return self.browser.hwnd
        if self.active_app is not None and self.active_app.hwnd is not None:
            return self.active_app.hwnd
        return None

    @property
    def active_project_path(self) -> str | None:
        return self.active_project_dir

    @property
    def last_touched_file(self) -> str | None:
        return self.recent_files[-1] if self.recent_files else None

    def record_browser_open(
        self,
        *,
        app_name: str,
        url: str,
        title: str | None = None,
        hwnd: int | None = None,
        pid: int | None = None,
        query: str | None = None,
    ) -> None:
        """Update the active browser session after opening or navigating."""
        current_hwnd = hwnd if hwnd is not None else (self.browser.hwnd if self.browser else None)
        current_pid = pid if pid is not None else (self.browser.pid if self.browser else None)
        cleaned_query = query.strip()[:200] if isinstance(query, str) and query.strip() else None
        if cleaned_query is None and self.browser is not None:
            cleaned_query = self.browser.last_query
        self.browser = BrowserTarget(
            app_name=app_name,
            hwnd=current_hwnd,
            pid=current_pid,
            url=url,
            title=title,
            last_query=cleaned_query,
        )
        if cleaned_query:
            self.last_search_query = cleaned_query
        self.touch("browser_open")

    def record_search_query(self, query: str) -> None:
        """Record the latest non-empty search query for multi-turn continuity."""
        cleaned = _clean_followup_query(query)
        if not cleaned:
            return
        self.last_search_query = cleaned
        if self.browser is not None:
            self.browser.last_query = cleaned
            self.browser.updated_at = datetime.now(UTC).isoformat()
        self.touch("search")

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

    def clear_active_target(self) -> None:
        """Reset tracked browser, desktop app, project path, and search query targets."""
        self.browser = None
        self.active_app = None
        self.active_project_dir = None
        self.last_cwd = None
        self.recent_files.clear()
        self.last_search_query = None
        self.touch("target_reset")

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
        query = _clean_followup_query(match.group(1))
        if not query:
            return None
        parsed_host = (urlsplit(self.browser.url).hostname or "").strip().lower().rstrip(".")
        encoded = quote_plus(query)
        for host, template in _SITE_SEARCH_TEMPLATES:
            if parsed_host == host or parsed_host.endswith(f".{host}"):
                target_url = template.format(q=encoded)
                return {
                    "tool_name": "launch_application",
                    "app_name": self.browser.app_name,
                    "hwnd": self.browser.hwnd,
                    "url": target_url,
                    "query": query,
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
        browser_obj: BrowserTarget | None = None
        if isinstance(browser_raw, dict):
            allowed_browser = {
                k: v
                for k, v in browser_raw.items()
                if k in {"app_name", "hwnd", "pid", "url", "title", "last_query", "updated_at"}
            }
            browser_obj = BrowserTarget(**allowed_browser)
        app_obj: DesktopAppTarget | None = None
        if isinstance(app_raw, dict) and app_raw.get("app_name"):
            allowed_app = {
                k: v
                for k, v in app_raw.items()
                if k in {"app_name", "hwnd", "pid", "title", "updated_at"}
            }
            app_obj = DesktopAppTarget(**allowed_app)
        last_query = payload.get("last_search_query")
        if last_query is None and browser_obj is not None:
            last_query = browser_obj.last_query
        return cls(
            session_id=str(payload["session_id"]),
            browser=browser_obj,
            active_app=app_obj,
            active_project_dir=payload.get("active_project_dir"),
            last_cwd=payload.get("last_cwd"),
            recent_files=list(payload.get("recent_files") or []),
            last_search_query=str(last_query)
            if isinstance(last_query, str) and last_query
            else None,
            last_intent=payload.get("last_intent"),
            updated_at=str(payload.get("updated_at") or datetime.now(UTC).isoformat()),
        )


class SessionRegistry:
    """In-memory + atomic JSON-backed store for active SessionContext records."""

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
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Session context payload must be a JSON object.")
                ctx = SessionContext.from_dict(data)
            except Exception as exc:
                logger.warning(
                    "Corrupt session context file %s (%s); resetting to clean state.",
                    path,
                    exc,
                )
                ctx = SessionContext(session_id=session_id)
        else:
            ctx = SessionContext(session_id=session_id)
        self._sessions[session_id] = ctx
        return ctx

    def save(self, ctx: SessionContext) -> None:
        ctx.touch()
        self._sessions[ctx.session_id] = ctx
        path = self._file_for(ctx.session_id)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_suffix(".tmp")
            serialized = json.dumps(ctx.to_dict(), indent=2)
            with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            tmp_path.replace(path)
