"""Section 6 Pillar 3: Web Page & RSS/Atom Watcher with SQLite snapshots and diff summaries."""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from uuid import uuid4

import httpx
from lxml import etree
from lxml import html as lxml_html
from pydantic import BaseModel, ConfigDict, Field

from aura.browser.contracts import (
    UNTRUSTED_WEB_NOTICE,
    BrowserConfig,
    BrowserSecurityError,
)
from aura.browser.untrusted import (
    compute_content_digest,
    extract_visible_text_from_html,
    fence_untrusted_web_content,
    sanitize_untrusted_text,
)
from aura.browser.url_security import (
    extract_domain,
    validate_and_normalize_url,
)

logger = logging.getLogger("aura.browser.page_watcher")

WatchFetcher = Callable[[str], Awaitable[tuple[str, str, int | None, str | None]]]
ClockFunc = Callable[[], datetime]

_DEFAULT_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
    ),
    re.compile(
        r"\b(?:updated|refreshed|posted|synced|last\s+checked)\s+"
        r"(?:\d+\s+(?:seconds?|minutes?|hours?|days?)\s+ago|just\s+now)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b\d{1,3}(?:,\d{3})*\s+(?:views?|visitors?|reads?)\b", re.IGNORECASE),
    re.compile(r"(?:©|copyright)\s*\d{4}(?:\s*-\s*\d{4})?[^\n]*", re.IGNORECASE),
    re.compile(
        r"^(?:accept\s+all\s+cookies|manage\s+cookie\s+preferences|cookie\s+settings)$",
        re.IGNORECASE,
    ),
)

_MAX_CUSTOM_IGNORE_PATTERNS = 12
_MAX_DIFF_ITEMS = 12


class WatchKind(StrEnum):
    """Target content type for a monitored web resource."""

    AUTO = "auto"
    WEBPAGE = "webpage"
    RSS = "rss"


class FeedItemSnapshot(BaseModel):
    """Normalized representation of a single RSS or Atom feed entry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    item_id: str = Field(min_length=1, max_length=400)
    title: str = ""
    link: str = ""
    published: str = ""
    summary: str = ""
    content_digest: str = Field(min_length=16, max_length=128)


class WebWatchRecord(BaseModel):
    """Persisted configuration and state metadata for one monitored URL or feed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    watch_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=160)
    url: str
    kind: WatchKind = WatchKind.AUTO
    check_interval_seconds: float = Field(default=300.0, ge=5.0, le=604800.0)
    alert_cooldown_seconds: float = Field(default=900.0, ge=0.0, le=604800.0)
    enabled: bool = True
    selector: str | None = None
    ignore_patterns: tuple[str, ...] = ()
    last_checked_at: datetime | None = None
    last_changed_at: datetime | None = None
    last_alerted_at: datetime | None = None
    last_digest: str | None = None
    created_at: datetime
    updated_at: datetime


class WatchSnapshotRecord(BaseModel):
    """Persisted point-in-time snapshot stored in SQLite for a web watch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_id: int = Field(ge=1)
    watch_id: str
    captured_at: datetime
    final_url: str
    title: str = ""
    detected_kind: WatchKind = WatchKind.WEBPAGE
    content_digest: str
    normalized_text: str
    feed_items: tuple[FeedItemSnapshot, ...] = ()
    changed: bool = False
    diff_summary: str = ""
    injection_warnings: tuple[str, ...] = ()


class WatchCheckResult(BaseModel):
    """Structured outcome of checking a single watch, summarizing only what changed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    watch_id: str
    name: str
    url: str
    final_url: str
    detected_kind: WatchKind
    checked_at: datetime
    is_baseline: bool = False
    changed: bool = False
    should_alert: bool = False
    alert_suppressed_by_cooldown: bool = False
    cooldown_remaining_seconds: float = Field(default=0.0, ge=0.0)
    added_lines: tuple[str, ...] = ()
    removed_lines: tuple[str, ...] = ()
    new_feed_items: tuple[FeedItemSnapshot, ...] = ()
    updated_feed_items: tuple[FeedItemSnapshot, ...] = ()
    removed_feed_item_ids: tuple[str, ...] = ()
    change_summary: str = ""
    fenced_diff: str = ""
    content_digest: str = ""
    injection_warnings: tuple[str, ...] = ()
    error: str | None = None
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _compile_ignore_patterns(patterns: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    if len(patterns) > _MAX_CUSTOM_IGNORE_PATTERNS:
        raise ValueError(
            f"At most {_MAX_CUSTOM_IGNORE_PATTERNS} ignore_patterns are permitted per watch."
        )
    for raw in patterns:
        cleaned = (raw or "").strip()
        if not cleaned:
            continue
        if len(cleaned) > 200:
            raise ValueError("Each ignore_pattern must be 200 characters or shorter.")
        try:
            compiled.append(re.compile(cleaned, re.IGNORECASE))
        except re.error as exc:
            raise ValueError(f"Invalid ignore_pattern regex '{cleaned}': {exc}") from exc
    return tuple(compiled)


def strip_volatile_noise(
    text: str,
    *,
    extra_patterns: Sequence[re.Pattern[str]] = (),
) -> str:
    """Remove volatile timestamps, counters, and custom noise patterns before diffing."""
    all_patterns = (*_DEFAULT_NOISE_PATTERNS, *extra_patterns)
    cleaned_lines: list[str] = []
    for raw_line in (text or "").splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        for pat in all_patterns:
            line = pat.sub("", line)
        line = " ".join(line.split()).strip(" -|•·:")
        if line:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _select_html_fragment(raw_html: str, selector: str | None) -> str:
    """Return HTML fragment matching a zero-dependency selector, or original HTML."""
    cleaned_sel = (selector or "").strip()
    if not cleaned_sel or not (raw_html or "").strip():
        return raw_html
    try:
        doc = lxml_html.fromstring(raw_html)
    except Exception as exc:
        logger.warning("Failed parsing HTML for selector '%s': %s", cleaned_sel, exc)
        return raw_html

    matches: list[Any] = []
    if cleaned_sel.startswith(("/", ".//")):
        matches = [el for el in doc.xpath(cleaned_sel) if getattr(el, "tag", None) is not None]
    elif cleaned_sel.startswith("#"):
        target_id = cleaned_sel[1:].strip()
        matches = [el for el in doc.xpath("//*[@id]") if el.get("id") == target_id]
    elif cleaned_sel.startswith("."):
        target_cls = cleaned_sel[1:].strip()
        matches = [
            el for el in doc.xpath("//*[@class]") if target_cls in (el.get("class") or "").split()
        ]
    elif re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", cleaned_sel):
        matches = list(doc.xpath(f"//{cleaned_sel.lower()}"))

    if not matches:
        return raw_html
    parts = [lxml_html.tostring(el, encoding="unicode") for el in matches[:8]]
    return "<html><body>" + "\n".join(parts) + "</body></html>"


def _local_tag_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", maxsplit=1)[1].lower()
    return tag.lower()


def _child_text(element: Any, names: tuple[str, ...]) -> str:
    for child in element:
        if _local_tag_name(child.tag) in names:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _atom_link(entry: Any) -> str:
    for child in entry:
        if _local_tag_name(child.tag) == "link":
            href = (child.get("href") or "").strip()
            rel = (child.get("rel") or "alternate").strip().lower()
            if href and rel in {"alternate", ""}:
                return href
            if href:
                return href
    return _child_text(entry, ("link",))


def parse_rss_or_atom_feed(
    raw_xml: str,
    *,
    max_items: int = 50,
    extra_ignore_patterns: Sequence[re.Pattern[str]] = (),
) -> tuple[str, tuple[FeedItemSnapshot, ...], tuple[str, ...]] | None:
    """Parse RSS 2.0 or Atom XML safely (no XXE/network) into normalized FeedItemSnapshots."""
    snippet = (raw_xml or "").lstrip()
    if not snippet.startswith("<"):
        return None
    head = snippet[:600].lower()
    if not any(tok in head for tok in ("<rss", "<feed", "<rdf:rdf", "http://www.w3.org/2005/atom")):
        return None

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        recover=True,
    )
    try:
        root = etree.fromstring(snippet.encode("utf-8", errors="replace"), parser=parser)
    except Exception as exc:
        logger.warning("Failed parsing RSS/Atom XML payload: %s", exc)
        return None
    if root is None:
        return None

    root_tag = _local_tag_name(root.tag)
    if root_tag not in {"rss", "feed", "rdf"}:
        return None

    warnings: list[str] = []
    feed_title = ""
    entries: list[Any] = []

    if root_tag == "feed":
        feed_title = _child_text(root, ("title",))
        entries = [el for el in root if _local_tag_name(el.tag) == "entry"]
    else:
        channel = next((el for el in root if _local_tag_name(el.tag) == "channel"), None)
        if channel is not None:
            feed_title = _child_text(channel, ("title",))
            entries = [el for el in channel if _local_tag_name(el.tag) == "item"]
        if not entries:
            entries = [el for el in root.iter() if _local_tag_name(el.tag) == "item"]

    clean_feed_title, title_warn = sanitize_untrusted_text(feed_title, max_chars=240)
    warnings.extend(title_warn)

    parsed_items: list[FeedItemSnapshot] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(entries[:max_items], start=1):
        raw_title = _child_text(entry, ("title",))
        raw_link = _atom_link(entry) if root_tag == "feed" else _child_text(entry, ("link",))
        raw_id = _child_text(entry, ("guid", "id")) or raw_link or f"{raw_title}#{idx}"
        raw_pub = _child_text(entry, ("pubdate", "updated", "published", "date"))
        raw_desc = _child_text(entry, ("description", "summary", "content"))

        if "<" in raw_desc and ">" in raw_desc:
            _, desc_text, desc_warn = extract_visible_text_from_html(raw_desc, max_chars=1200)
        else:
            desc_text, desc_warn = sanitize_untrusted_text(raw_desc, max_chars=1200)

        clean_title, t_warn = sanitize_untrusted_text(raw_title, max_chars=240)
        clean_link, _ = sanitize_untrusted_text(raw_link, max_chars=500)
        clean_pub, _ = sanitize_untrusted_text(raw_pub, max_chars=120)
        clean_id, _ = sanitize_untrusted_text(raw_id, max_chars=380)
        warnings.extend(t_warn)
        warnings.extend(desc_warn)

        item_id = clean_id or f"item-{idx}"
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)

        norm_desc = strip_volatile_noise(desc_text, extra_patterns=extra_ignore_patterns)
        digest_basis = f"{clean_title}\n{clean_link}\n{norm_desc}"
        parsed_items.append(
            FeedItemSnapshot(
                item_id=item_id,
                title=clean_title or item_id,
                link=clean_link,
                published=clean_pub,
                summary=norm_desc[:500],
                content_digest=compute_content_digest(digest_basis),
            )
        )

    return (
        clean_feed_title or "Feed",
        tuple(parsed_items),
        tuple(dict.fromkeys(warnings)),
    )


def diff_normalized_lines(
    previous_text: str,
    current_text: str,
    *,
    max_lines: int = _MAX_DIFF_ITEMS,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Compute concise added and removed lines between two normalized text snapshots."""
    prev_lines = [ln for ln in (previous_text or "").splitlines() if ln.strip()]
    curr_lines = [ln for ln in (current_text or "").splitlines() if ln.strip()]
    matcher = difflib.SequenceMatcher(a=prev_lines, b=curr_lines)

    added: list[str] = []
    removed: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in {"replace", "delete"}:
            for line in prev_lines[i1:i2]:
                if len(removed) < max_lines:
                    removed.append(line[:240])
        if tag in {"replace", "insert"}:
            for line in curr_lines[j1:j2]:
                if len(added) < max_lines:
                    added.append(line[:240])
    return tuple(added), tuple(removed)


def diff_feed_items(
    previous_items: Sequence[FeedItemSnapshot],
    current_items: Sequence[FeedItemSnapshot],
    *,
    max_items: int = _MAX_DIFF_ITEMS,
) -> tuple[tuple[FeedItemSnapshot, ...], tuple[FeedItemSnapshot, ...], tuple[str, ...]]:
    """Compare RSS/Atom item snapshots and return (new, updated, removed_ids)."""
    prev_map = {item.item_id: item for item in previous_items}
    curr_map = {item.item_id: item for item in current_items}

    new_items: list[FeedItemSnapshot] = []
    updated_items: list[FeedItemSnapshot] = []
    for item in current_items:
        old = prev_map.get(item.item_id)
        if old is None:
            if len(new_items) < max_items:
                new_items.append(item)
        elif old.content_digest != item.content_digest:
            if len(updated_items) < max_items:
                updated_items.append(item)

    removed_ids = tuple(item.item_id for item in previous_items if item.item_id not in curr_map)[
        :max_items
    ]
    return tuple(new_items), tuple(updated_items), removed_ids


def _format_webpage_change_summary(
    name: str,
    added: Sequence[str],
    removed: Sequence[str],
) -> str:
    parts: list[str] = [f"'{name}' changed (+{len(added)} added, -{len(removed)} removed line(s)):"]
    for line in added[:5]:
        parts.append(f"+ {line}")
    for line in removed[:5]:
        parts.append(f"- {line}")
    return "\n".join(parts)


def _format_feed_change_summary(
    name: str,
    new_items: Sequence[FeedItemSnapshot],
    updated_items: Sequence[FeedItemSnapshot],
    removed_ids: Sequence[str],
) -> str:
    parts: list[str] = [
        f"Feed '{name}' updated ({len(new_items)} new, "
        f"{len(updated_items)} modified, {len(removed_ids)} removed):"
    ]
    for item in new_items[:5]:
        suffix = f" ({item.link})" if item.link else ""
        parts.append(f"+ [NEW] {item.title}{suffix}")
    for item in updated_items[:5]:
        parts.append(f"~ [UPDATED] {item.title}")
    for rem_id in removed_ids[:3]:
        parts.append(f"- [REMOVED] {rem_id}")
    return "\n".join(parts)


class WebPageWatcherService:
    """SQLite-backed URL and RSS/Atom watcher with diff-only summaries and alert cooldowns."""

    def __init__(
        self,
        config: BrowserConfig,
        db_path: str | Path,
        *,
        fetcher: WatchFetcher | None = None,
        clock: ClockFunc = _utc_now,
        max_concurrency: int = 4,
        max_redirects: int = 5,
    ) -> None:
        self._config = config
        self._db_path = Path(db_path).expanduser().resolve()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._fetcher = fetcher
        self._clock = clock
        self._max_concurrency = max(1, min(int(max_concurrency), 12))
        self._max_redirects = max(0, min(int(max_redirects), 10))
        self._init_schema()

    @property
    def db_path(self) -> Path:
        """Return the resolved SQLite database file path."""
        return self._db_path

    @contextmanager
    def _connect(self) -> Any:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS watches (
                    watch_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    check_interval_seconds REAL NOT NULL,
                    alert_cooldown_seconds REAL NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    selector TEXT,
                    ignore_patterns_json TEXT NOT NULL DEFAULT '[]',
                    last_checked_at TEXT,
                    last_changed_at TEXT,
                    last_alerted_at TEXT,
                    last_digest TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watch_snapshots (
                    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    watch_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    final_url TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    detected_kind TEXT NOT NULL,
                    content_digest TEXT NOT NULL,
                    normalized_text TEXT NOT NULL,
                    feed_items_json TEXT NOT NULL DEFAULT '[]',
                    changed INTEGER NOT NULL DEFAULT 0,
                    diff_summary TEXT NOT NULL DEFAULT '',
                    injection_warnings_json TEXT NOT NULL DEFAULT '[]',
                    FOREIGN KEY (watch_id) REFERENCES watches(watch_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_watch_snapshots_watch_time
                    ON watch_snapshots(watch_id, snapshot_id DESC);
                """
            )

    def _validate_url(self, raw_url: str) -> str:
        return validate_and_normalize_url(
            raw_url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
        )

    def _row_to_watch(self, row: sqlite3.Row) -> WebWatchRecord:
        raw_patterns = json.loads(row["ignore_patterns_json"] or "[]")
        return WebWatchRecord(
            watch_id=str(row["watch_id"]),
            name=str(row["name"]),
            url=str(row["url"]),
            kind=WatchKind(str(row["kind"])),
            check_interval_seconds=float(row["check_interval_seconds"]),
            alert_cooldown_seconds=float(row["alert_cooldown_seconds"]),
            enabled=bool(row["enabled"]),
            selector=row["selector"],
            ignore_patterns=tuple(str(p) for p in raw_patterns),
            last_checked_at=_parse_iso_dt(row["last_checked_at"]),
            last_changed_at=_parse_iso_dt(row["last_changed_at"]),
            last_alerted_at=_parse_iso_dt(row["last_alerted_at"]),
            last_digest=row["last_digest"],
            created_at=_parse_iso_dt(row["created_at"]) or _utc_now(),
            updated_at=_parse_iso_dt(row["updated_at"]) or _utc_now(),
        )

    def _row_to_snapshot(self, row: sqlite3.Row) -> WatchSnapshotRecord:
        raw_items = json.loads(row["feed_items_json"] or "[]")
        items = tuple(FeedItemSnapshot.model_validate(item) for item in raw_items)
        raw_warnings = json.loads(row["injection_warnings_json"] or "[]")
        return WatchSnapshotRecord(
            snapshot_id=int(row["snapshot_id"]),
            watch_id=str(row["watch_id"]),
            captured_at=_parse_iso_dt(row["captured_at"]) or _utc_now(),
            final_url=str(row["final_url"]),
            title=str(row["title"] or ""),
            detected_kind=WatchKind(str(row["detected_kind"])),
            content_digest=str(row["content_digest"]),
            normalized_text=str(row["normalized_text"]),
            feed_items=items,
            changed=bool(row["changed"]),
            diff_summary=str(row["diff_summary"] or ""),
            injection_warnings=tuple(str(w) for w in raw_warnings),
        )

    def add_watch(
        self,
        *,
        name: str,
        url: str,
        kind: WatchKind = WatchKind.AUTO,
        check_interval_seconds: float = 300.0,
        alert_cooldown_seconds: float = 900.0,
        selector: str | None = None,
        ignore_patterns: Sequence[str] = (),
        watch_id: str | None = None,
    ) -> WebWatchRecord:
        """Register a validated URL or RSS/Atom feed watch in SQLite."""
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Watch name must be a non-empty string.")
        normalized_url = self._validate_url(url)
        _compile_ignore_patterns(ignore_patterns)
        interval = max(5.0, min(float(check_interval_seconds), 604800.0))
        cooldown = max(0.0, min(float(alert_cooldown_seconds), 604800.0))

        wid = (watch_id or f"watch_{uuid4().hex[:12]}").strip()
        now_iso = self._clock().isoformat()
        clean_patterns = [p.strip() for p in ignore_patterns if p and p.strip()]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO watches (
                    watch_id, name, url, kind, check_interval_seconds,
                    alert_cooldown_seconds, enabled, selector, ignore_patterns_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    wid,
                    cleaned_name[:160],
                    normalized_url,
                    kind.value,
                    interval,
                    cooldown,
                    selector.strip() if selector and selector.strip() else None,
                    json.dumps(clean_patterns),
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM watches WHERE watch_id = ?", (wid,)).fetchone()
        return self._row_to_watch(row)

    def get_watch(self, watch_id: str) -> WebWatchRecord | None:
        """Fetch one persisted watch record or None if not found."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?",
                (watch_id,),
            ).fetchone()
        return self._row_to_watch(row) if row is not None else None

    def list_watches(self, *, enabled_only: bool = False) -> tuple[WebWatchRecord, ...]:
        """List persisted watches ordered deterministically by creation time and ID."""
        query = "SELECT * FROM watches"
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY created_at ASC, watch_id ASC"
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        return tuple(self._row_to_watch(row) for row in rows)

    def set_watch_enabled(self, watch_id: str, enabled: bool) -> WebWatchRecord:
        """Enable or pause an existing watch."""
        now_iso = self._clock().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE watches SET enabled = ?, updated_at = ? WHERE watch_id = ?",
                (1 if enabled else 0, now_iso, watch_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Watch '{watch_id}' was not found.")
            row = conn.execute(
                "SELECT * FROM watches WHERE watch_id = ?",
                (watch_id,),
            ).fetchone()
        return self._row_to_watch(row)

    def remove_watch(self, watch_id: str) -> bool:
        """Delete a watch and cascade-delete all of its stored snapshots."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM watches WHERE watch_id = ?", (watch_id,))
        return cur.rowcount > 0

    def get_snapshot_history(
        self,
        watch_id: str,
        *,
        limit: int = 10,
    ) -> tuple[WatchSnapshotRecord, ...]:
        """Return recent snapshots for watch_id ordered newest-first."""
        cap = max(1, min(int(limit), 100))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM watch_snapshots
                WHERE watch_id = ?
                ORDER BY snapshot_id DESC
                LIMIT ?
                """,
                (watch_id, cap),
            ).fetchall()
        return tuple(self._row_to_snapshot(row) for row in rows)

    async def _http_fetch_validated(
        self,
        url: str,
        *,
        client: httpx.AsyncClient,
    ) -> tuple[str, str, int | None, str | None]:
        current_url = self._validate_url(url)
        for _hop in range(self._max_redirects + 1):
            response = await client.get(current_url, follow_redirects=False)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location", "").strip()
                if not location:
                    raise BrowserSecurityError(
                        f"Redirect from '{current_url}' did not include a Location header."
                    )
                current_url = self._validate_url(urljoin(current_url, location))
                continue

            max_bytes = min(self._config.max_download_bytes, 4 * 1024 * 1024)
            body = response.content[:max_bytes].decode(
                response.encoding or "utf-8",
                errors="replace",
            )
            return current_url, body, response.status_code, response.headers.get("content-type")

        raise BrowserSecurityError(
            f"Exceeded maximum redirect hops ({self._max_redirects}) for '{url}'."
        )

    async def _fetch_raw(
        self,
        url: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[str, str, int | None, str | None]:
        validated = self._validate_url(url)
        if self._fetcher is not None:
            final_raw, body, status_code, content_type = await self._fetcher(validated)
            final_url = self._validate_url(final_raw)
            return final_url, body, status_code, content_type

        if client is not None:
            return await self._http_fetch_validated(validated, client=client)

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self._config.navigation_timeout_seconds),
            headers={"User-Agent": "AURA-AI-WebWatcher/1.0"},
        ) as owned_client:
            return await self._http_fetch_validated(validated, client=owned_client)

    def _extract_watch_content(
        self,
        watch: WebWatchRecord,
        raw_body: str,
        *,
        final_url: str,
        content_type: str | None,
    ) -> tuple[WatchKind, str, str, tuple[FeedItemSnapshot, ...], str, tuple[str, ...]]:
        extra_pats = _compile_ignore_patterns(watch.ignore_patterns)
        ctype = (content_type or "").lower()
        want_rss = watch.kind is WatchKind.RSS or (
            watch.kind is WatchKind.AUTO
            and (
                any(tok in ctype for tok in ("rss", "atom", "xml"))
                or raw_body.lstrip()[:300].lower().startswith(("<?xml", "<rss", "<feed"))
            )
        )

        if want_rss:
            parsed_feed = parse_rss_or_atom_feed(
                raw_body,
                extra_ignore_patterns=extra_pats,
            )
            if parsed_feed is not None:
                title, items, warnings = parsed_feed
                normalized_text = "\n".join(
                    f"{it.item_id} | {it.title} | {it.summary}" for it in items
                )
                digest_source = (
                    "\n".join(f"{it.item_id}:{it.content_digest}" for it in items) or final_url
                )
                return (
                    WatchKind.RSS,
                    title,
                    normalized_text,
                    items,
                    compute_content_digest(digest_source),
                    warnings,
                )

        looks_html = "html" in ctype or any(
            tok in raw_body[:512].lower() for tok in ("<html", "<body", "<div", "<p>", "<article")
        )
        if looks_html:
            fragment = _select_html_fragment(raw_body, watch.selector)
            title, visible_text, warnings = extract_visible_text_from_html(
                fragment,
                max_chars=self._config.max_page_text_chars,
            )
        else:
            title = extract_domain(final_url)
            visible_text, warnings = sanitize_untrusted_text(
                raw_body,
                max_chars=self._config.max_page_text_chars,
            )

        normalized = strip_volatile_noise(visible_text, extra_patterns=extra_pats)
        digest = compute_content_digest(normalized or final_url)
        return (
            WatchKind.WEBPAGE,
            title or extract_domain(final_url),
            normalized,
            (),
            digest,
            warnings,
        )

    async def check_watch(
        self,
        watch_id: str,
        *,
        force_alert: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> WatchCheckResult:
        """Fetch watch_id, diff against latest SQLite snapshot, and evaluate alert cooldown."""
        watch = self.get_watch(watch_id)
        if watch is None:
            raise KeyError(f"Watch '{watch_id}' was not found.")

        now = self._clock()
        final_url, raw_body, _status_code, content_type = await self._fetch_raw(
            watch.url,
            client=client,
        )
        (
            detected_kind,
            title,
            normalized_text,
            feed_items,
            digest,
            warnings,
        ) = self._extract_watch_content(
            watch,
            raw_body,
            final_url=final_url,
            content_type=content_type,
        )

        history = self.get_snapshot_history(watch_id, limit=1)
        previous = history[0] if history else None

        is_baseline = previous is None
        changed = False
        added_lines: tuple[str, ...] = ()
        removed_lines: tuple[str, ...] = ()
        new_feed_items: tuple[FeedItemSnapshot, ...] = ()
        updated_feed_items: tuple[FeedItemSnapshot, ...] = ()
        removed_feed_ids: tuple[str, ...] = ()
        change_summary = ""

        if is_baseline:
            if detected_kind is WatchKind.RSS:
                change_summary = (
                    f"Baseline captured for feed '{watch.name}' ({len(feed_items)} item(s))."
                )
            else:
                line_count = len([ln for ln in normalized_text.splitlines() if ln.strip()])
                change_summary = (
                    f"Baseline captured for '{watch.name}' ({line_count} normalized line(s))."
                )
        elif previous is not None and previous.content_digest == digest:
            changed = False
            change_summary = f"No substantive changes detected for '{watch.name}'."
        elif previous is not None:
            changed = True
            if detected_kind is WatchKind.RSS:
                new_feed_items, updated_feed_items, removed_feed_ids = diff_feed_items(
                    previous.feed_items,
                    feed_items,
                )
                change_summary = _format_feed_change_summary(
                    watch.name,
                    new_feed_items,
                    updated_feed_items,
                    removed_feed_ids,
                )
            else:
                added_lines, removed_lines = diff_normalized_lines(
                    previous.normalized_text,
                    normalized_text,
                )
                change_summary = _format_webpage_change_summary(
                    watch.name,
                    added_lines,
                    removed_lines,
                )

        should_alert = False
        suppressed = False
        remaining_cooldown = 0.0
        new_last_alerted_at = watch.last_alerted_at

        if changed:
            if force_alert or watch.last_alerted_at is None:
                should_alert = True
                new_last_alerted_at = now
            else:
                elapsed = (now - watch.last_alerted_at).total_seconds()
                if elapsed >= watch.alert_cooldown_seconds:
                    should_alert = True
                    new_last_alerted_at = now
                else:
                    suppressed = True
                    remaining_cooldown = round(
                        max(0.0, watch.alert_cooldown_seconds - elapsed),
                        2,
                    )

        fenced_diff = fence_untrusted_web_content(
            change_summary,
            source_url=final_url,
            label="WEB_WATCH_DIFF",
        )

        with self._connect() as conn:
            if is_baseline or changed:
                conn.execute(
                    """
                    INSERT INTO watch_snapshots (
                        watch_id, captured_at, final_url, title, detected_kind,
                        content_digest, normalized_text, feed_items_json,
                        changed, diff_summary, injection_warnings_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        watch.watch_id,
                        now.isoformat(),
                        final_url,
                        title,
                        detected_kind.value,
                        digest,
                        normalized_text,
                        json.dumps([it.model_dump(mode="json") for it in feed_items]),
                        1 if changed else 0,
                        change_summary,
                        json.dumps(list(warnings)),
                    ),
                )

            conn.execute(
                """
                UPDATE watches
                SET last_checked_at = ?,
                    last_changed_at = ?,
                    last_alerted_at = ?,
                    last_digest = ?,
                    updated_at = ?
                WHERE watch_id = ?
                """,
                (
                    now.isoformat(),
                    now.isoformat()
                    if changed
                    else (watch.last_changed_at.isoformat() if watch.last_changed_at else None),
                    new_last_alerted_at.isoformat() if new_last_alerted_at else None,
                    digest,
                    now.isoformat(),
                    watch.watch_id,
                ),
            )

        return WatchCheckResult(
            watch_id=watch.watch_id,
            name=watch.name,
            url=watch.url,
            final_url=final_url,
            detected_kind=detected_kind,
            checked_at=now,
            is_baseline=is_baseline,
            changed=changed,
            should_alert=should_alert,
            alert_suppressed_by_cooldown=suppressed,
            cooldown_remaining_seconds=remaining_cooldown,
            added_lines=added_lines,
            removed_lines=removed_lines,
            new_feed_items=new_feed_items,
            updated_feed_items=updated_feed_items,
            removed_feed_item_ids=removed_feed_ids,
            change_summary=change_summary,
            fenced_diff=fenced_diff,
            content_digest=digest,
            injection_warnings=warnings,
        )

    async def check_due_watches(
        self,
        *,
        force_all: bool = False,
    ) -> tuple[WatchCheckResult, ...]:
        """Check all enabled watches that are due under bounded concurrency."""
        now = self._clock()
        due: list[WebWatchRecord] = []
        for watch in self.list_watches(enabled_only=True):
            if force_all or watch.last_checked_at is None:
                due.append(watch)
                continue
            elapsed = (now - watch.last_checked_at).total_seconds()
            if elapsed >= watch.check_interval_seconds:
                due.append(watch)

        if not due:
            return ()

        semaphore = asyncio.Semaphore(self._max_concurrency)

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self._config.navigation_timeout_seconds),
            headers={"User-Agent": "AURA-AI-WebWatcher/1.0"},
        ) as client:

            async def _run_one(watch: WebWatchRecord) -> WatchCheckResult:
                async with semaphore:
                    try:
                        return await self.check_watch(watch.watch_id, client=client)
                    except Exception as exc:
                        logger.warning(
                            "Web watch '%s' (%s) check failed: %s",
                            watch.watch_id,
                            watch.url,
                            exc,
                        )
                        return WatchCheckResult(
                            watch_id=watch.watch_id,
                            name=watch.name,
                            url=watch.url,
                            final_url=watch.url,
                            detected_kind=watch.kind,
                            checked_at=self._clock(),
                            change_summary=f"Check failed for '{watch.name}': {exc}",
                            error=str(exc),
                        )

            results = await asyncio.gather(*(_run_one(w) for w in due))
        return tuple(results)
