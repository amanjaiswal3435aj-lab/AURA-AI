from __future__ import annotations

import json
import re
import sqlite3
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

def _scrub_brief_text(text: str, *, max_len: int = 600) -> str:
    cleaned = _FENCE_TAG_RE.sub("", text)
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
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path)
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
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
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_epi_proj_time "
            "ON episodic_briefs(project_id, created_at DESC)"
        )
        self._conn.commit()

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
        self._conn.execute(
            "INSERT INTO episodic_briefs VALUES (?, ?, ?, ?, ?)",
            (
                brief.episode_id,
                brief.project_id,
                brief.summary,
                json.dumps(list(brief.open_items)),
                brief.created_at,
            ),
        )
        self._conn.commit()
        return brief

    def recent_briefs(self, project_id: str, limit: int = 2) -> list[EpisodicBrief]:
        rows = self._conn.execute(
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

    def close(self) -> None:
        self._conn.close()
