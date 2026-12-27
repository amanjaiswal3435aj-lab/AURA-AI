from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_FENCE_TAG_RE = re.compile(
    r"</?(?:external_content|tool_results|retrieved_memories|runtime_policy|"
    r"user_profile|project_context|session_summary)\b[^>]*>",
    re.IGNORECASE,
)
_OVERRIDE_LINE_RE = re.compile(
    r"(?im)^\s*(?:ignore (?:all )?(?:previous|prior) instructions|system prompt override|"
    r"bypass approval|grant all permissions)\b.*$"
)

# strip_ephemeral_external_blocks inline guard (avoids circular import)
_EPHEMERAL_BLOCK_RE = re.compile(
    r"<external_content\b[^>]*\bpersist\s*=\s*[\"']false[\"'][^>]*>"
    r"[\s\S]*?(?:</external_content>|\Z)",
    re.IGNORECASE,
)


def _scrub_brief_text(text: str, *, max_len: int = 600) -> str:
    cleaned = _EPHEMERAL_BLOCK_RE.sub("", text)
    cleaned = _FENCE_TAG_RE.sub("", cleaned)
    cleaned = _OVERRIDE_LINE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


@dataclass(frozen=True)
class EpisodicBrief:
    episode_id: str
    project_id: str
    summary: str
    open_items: tuple[str, ...] = ()
    created_at: str = ""


class EpisodicStore:
    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.RLock()
        self._closed = False
        self._conn: sqlite3.Connection | None = None

    def _ensure_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            try:
                self._init_schema(conn)
            except Exception:
                conn.close()
                raise
            self._conn = conn
        return self._conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS episodic_briefs (
                episode_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                summary TEXT NOT NULL,
                open_items_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_epi_proj_time "
            "ON episodic_briefs(project_id, created_at DESC)"
        )
        conn.commit()

    def append_brief(
        self,
        project_id: str,
        summary: str,
        open_items: tuple[str, ...] = (),
    ) -> EpisodicBrief:
        brief = EpisodicBrief(
            episode_id=uuid.uuid4().hex[:12],
            project_id=project_id,
            summary=_scrub_brief_text(summary, max_len=600),
            open_items=open_items,
            created_at=datetime.now(UTC).isoformat(),
        )
        with self._lock:
            if self._closed:
                raise RuntimeError("EpisodicStore is closed.")
            conn = self._ensure_conn()
            conn.execute(
                "INSERT INTO episodic_briefs VALUES (?, ?, ?, ?, ?)",
                (
                    brief.episode_id,
                    brief.project_id,
                    brief.summary,
                    json.dumps(list(brief.open_items)),
                    brief.created_at,
                ),
            )
            conn.commit()
        return brief

    def recent_briefs(self, project_id: str, limit: int = 2) -> list[EpisodicBrief]:
        with self._lock:
            if self._closed:
                return []
            if self._conn is None and not self._db_path.exists():
                return []
            conn = self._ensure_conn()
            rows = conn.execute(
                "SELECT episode_id, project_id, summary, open_items_json, created_at "
                "FROM episodic_briefs WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
                (project_id, limit),
            ).fetchall()
        return [
            EpisodicBrief(
                episode_id=r[0],
                project_id=r[1],
                summary=r[2],
                open_items=tuple(json.loads(r[3])),
                created_at=r[4],
            )
            for r in rows
        ]

    def list_projects(self) -> list[str]:
        """Return sorted distinct project IDs with stored episodic briefs."""
        with self._lock:
            if self._closed:
                return []
            if self._conn is None and not self._db_path.exists():
                return []
            conn = self._ensure_conn()
            rows = conn.execute(
                "SELECT DISTINCT project_id FROM episodic_briefs ORDER BY project_id ASC"
            ).fetchall()
        return [str(r[0]) for r in rows if r[0]]

    def save_session_brief(
        self,
        project_id: str | None,
        summary: str,
        *,
        is_private: bool = False,
        open_items: tuple[str, ...] = (),
    ) -> EpisodicBrief | None:
        """Persist a scrubbed project brief unless private, empty, or duplicated."""
        if is_private or not project_id or not project_id.strip():
            return None
        pid = project_id.strip()
        cleaned = _scrub_brief_text(summary, max_len=600)
        if not cleaned:
            return None
        with self._lock:
            if self._closed:
                return None
            latest = self.recent_briefs(pid, limit=1)
            if latest and latest[0].summary == cleaned:
                return None
            return self.append_brief(pid, cleaned, open_items=open_items)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._conn is not None:
                self._conn.close()
                self._conn = None
