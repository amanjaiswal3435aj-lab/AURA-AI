"""Bi-directional notes and knowledge sync connector for Obsidian, Notion, and Markdown."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class SyncedNoteRecord:
    """Represent a note synchronized between local workspace and external target."""

    slug: str
    title: str
    content: str
    target: str = "obsidian"
    tasks: list[str] = field(default_factory=list)


class NotesKnowledgeSyncConnector:
    """Synchronize daily notes, tasks, and research summaries bi-directionally."""

    def __init__(self) -> None:
        self._store: dict[str, SyncedNoteRecord] = {}

    def push_note(
        self,
        slug: str,
        title: str,
        content: str,
        *,
        target: str = "obsidian",
        tasks: list[str] | None = None,
    ) -> SyncedNoteRecord:
        """Push or update a note record into the sync store."""
        extracted_tasks = list(tasks) if tasks is not None else self._extract_tasks(content)
        record = SyncedNoteRecord(
            slug=slug,
            title=title,
            content=content,
            target=target,
            tasks=extracted_tasks,
        )
        self._store[slug] = record
        return record

    def pull_note(self, slug: str) -> SyncedNoteRecord | None:
        """Retrieve a synchronized note record by slug."""
        return self._store.get(slug)

    def sync_bidirectional(
        self,
        incoming_records: list[SyncedNoteRecord],
    ) -> list[SyncedNoteRecord]:
        """Merge remote/external note records into local state and return updated items."""
        updated: list[SyncedNoteRecord] = []
        for incoming in incoming_records:
            existing = self._store.get(incoming.slug)
            merged_tasks = list(
                dict.fromkeys([*(existing.tasks if existing else []), *incoming.tasks])
            )
            merged = SyncedNoteRecord(
                slug=incoming.slug,
                title=incoming.title or (existing.title if existing else incoming.slug),
                content=incoming.content,
                target=incoming.target or (existing.target if existing else "markdown"),
                tasks=merged_tasks,
            )
            self._store[incoming.slug] = merged
            updated.append(merged)
        return updated

    def sync_vault_directory(
        self,
        vault_dir: Path,
        *,
        target: str = "obsidian",
    ) -> list[SyncedNoteRecord]:
        """Synchronize all Markdown files in vault_dir bi-directionally with local state."""
        vault_dir.mkdir(parents=True, exist_ok=True)
        disk_records: list[SyncedNoteRecord] = []

        for md_path in sorted(vault_dir.glob("*.md")):
            raw_text = md_path.read_text(encoding="utf-8")
            slug = md_path.stem
            title = self._extract_title(raw_text, fallback=slug)
            tasks = self._extract_tasks(raw_text)
            disk_records.append(
                SyncedNoteRecord(
                    slug=slug,
                    title=title,
                    content=raw_text,
                    target=target,
                    tasks=tasks,
                )
            )

        if disk_records:
            self.sync_bidirectional(disk_records)

        synced_all: list[SyncedNoteRecord] = []
        for slug in sorted(self._store):
            record = self._store[slug]
            rendered = self._render_markdown(record)
            record.content = rendered
            (vault_dir / f"{slug}.md").write_text(rendered, encoding="utf-8")
            synced_all.append(record)

        return synced_all

    @staticmethod
    def _extract_title(content: str, *, fallback: str) -> str:
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                heading = stripped[2:].strip()
                if heading:
                    return heading
        return fallback

    @staticmethod
    def _render_markdown(record: SyncedNoteRecord) -> str:
        body = record.content.strip()
        lines = body.splitlines() if body else []
        if not lines or not lines[0].lstrip().startswith("# "):
            lines = [f"# {record.title}", "", *lines] if lines else [f"# {record.title}"]

        existing_lines = {line.strip() for line in lines}
        missing_tasks = [t for t in record.tasks if t.strip() not in existing_lines]
        if missing_tasks:
            if lines and lines[-1].strip() != "":
                lines.append("")
            lines.extend(missing_tasks)

        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def _extract_tasks(content: str) -> list[str]:
        tasks: list[str] = []
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith(("- [ ] ", "* [ ] ", "TODO:")):
                tasks.append(stripped)
        return tasks
