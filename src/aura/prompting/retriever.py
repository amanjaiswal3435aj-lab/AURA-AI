"""Milestone 4: MemoryRetriever adapter over AURA's existing MemoryService and stores."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from aura.prompting.contracts import ContextProvenance
from aura.prompting.profiles import _SECRET_VALUE_PATTERNS

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "about",
        "into",
        "your",
        "what",
        "when",
        "where",
        "which",
        "have",
        "does",
        "make",
        "help",
    }
)


def _tokenize(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if len(tok) > 1 and tok not in _STOPWORDS
    }


def _contains_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_VALUE_PATTERNS)


def _normalize_fingerprint(title: str, content: str) -> str:
    merged = " ".join(f"{title} {content}".lower().split())
    return merged


def _recency_score(updated_at: datetime | None, now: datetime) -> float:
    if updated_at is None:
        return 0.5
    aware = updated_at if updated_at.tzinfo is not None else updated_at.replace(tzinfo=UTC)
    age_days = max(0.0, (now - aware).total_seconds() / 86400.0)
    return max(0.2, 1.0 / (1.0 + age_days / 30.0))


class RetrievedMemoryItem(BaseModel):
    """Normalized memory record with provenance and conflict annotation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_id: str = Field(min_length=1, max_length=160)
    category: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=2000)
    project_key: str | None = Field(default=None, max_length=100)
    provenance: ContextProvenance
    conflict_warning: str | None = Field(default=None, max_length=300)


class MemoryRetrievalResult(BaseModel):
    """Result of retrieving relevant memories with diagnostics and graceful fallback."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[RetrievedMemoryItem, ...] = ()
    conflicts: tuple[str, ...] = ()
    filtered_out_count: int = Field(default=0, ge=0)
    deduplicated_count: int = Field(default=0, ge=0)
    retrieval_ms: float = Field(default=0.0, ge=0.0)
    degraded: bool = False
    error_message: str | None = None


class MemoryRetriever:
    """Retrieves, scores, deduplicates, and filters memories from existing AURA stores."""

    def __init__(
        self,
        *,
        memory_service: Any | None = None,
        personal_store: Any | None = None,
        min_relevance: float = 0.12,
        default_limit: int = 6,
    ) -> None:
        self._memory_service = memory_service
        self._personal_store = personal_store
        self._min_relevance = min_relevance
        self._default_limit = default_limit

    def _matches_project_scope(
        self,
        item_project: str | None,
        requested_project: str | None,
    ) -> bool:
        if item_project is None or not item_project.strip():
            return True
        norm_item = item_project.strip().lower()
        if requested_project is None:
            return False
        return norm_item == requested_project.strip().lower()

    def _collect_from_personal_store(
        self,
        query: str,
        *,
        categories: Sequence[str] | None,
        project_key: str | None,
        now: datetime,
    ) -> list[RetrievedMemoryItem]:
        if self._personal_store is None or not hasattr(self._personal_store, "list_memories"):
            return []
        query_tokens = _tokenize(query)
        raw_entries = self._personal_store.list_memories()
        items: list[RetrievedMemoryItem] = []
        allowed_cats = {c.lower() for c in categories} if categories else None

        for entry in raw_entries:
            cat_val = str(getattr(entry, "category", "general"))
            if hasattr(cat_val, "value"):
                cat_val = str(cat_val.value)
            if allowed_cats is not None and cat_val.lower() not in allowed_cats:
                continue

            entry_proj = getattr(entry, "project_name", None)
            if not self._matches_project_scope(entry_proj, project_key):
                continue

            key_text = str(getattr(entry, "key", "memory")).strip() or "memory"
            val_text = str(getattr(entry, "value", "")).strip()
            if not val_text or _contains_secret(val_text) or _contains_secret(key_text):
                continue

            entry_tokens = _tokenize(f"{key_text} {val_text}")
            if query_tokens and entry_tokens:
                overlap = len(query_tokens & entry_tokens) / max(1, len(query_tokens))
            else:
                overlap = 0.25 if getattr(entry, "pinned", False) else 0.0

            confidence = float(getattr(entry, "confidence", 0.8))
            updated_raw = getattr(entry, "updated_at", None)
            updated_dt: datetime | None = None
            if isinstance(updated_raw, datetime):
                updated_dt = updated_raw
            elif isinstance(updated_raw, str):
                try:
                    updated_dt = datetime.fromisoformat(updated_raw)
                except ValueError:
                    updated_dt = None

            recency = _recency_score(updated_dt, now)
            pinned_bonus = 0.15 if getattr(entry, "pinned", False) else 0.0
            score = min(
                1.0,
                (0.60 * overlap) + (0.20 * confidence) + (0.20 * recency) + pinned_bonus,
            )

            if overlap == 0.0 and not getattr(entry, "pinned", False):
                continue
            if score < self._min_relevance:
                continue

            provenance = ContextProvenance(
                source_type=f"personal_memory:{getattr(entry, 'source', 'stored')}",
                source_id=str(getattr(entry, "memory_id", key_text)),
                retrieved_at=now,
                confidence=max(0.0, min(1.0, confidence)),
                relevance_score=round(score, 4),
                last_verified_at=updated_dt.date().isoformat() if updated_dt else None,
                user_confirmed=bool(getattr(entry, "pinned", False)),
            )
            items.append(
                RetrievedMemoryItem(
                    memory_id=str(getattr(entry, "memory_id", f"pm:{key_text}")),
                    category=cat_val,
                    title=key_text,
                    content=val_text[:2000],
                    project_key=entry_proj,
                    provenance=provenance,
                )
            )
        return items

    async def _collect_from_memory_service(
        self,
        query: str,
        *,
        categories: Sequence[str] | None,
        project_key: str | None,
        limit: int,
        now: datetime,
    ) -> list[RetrievedMemoryItem]:
        if self._memory_service is None or not hasattr(self._memory_service, "retrieve"):
            return []

        kwargs: dict[str, Any] = {"limit": max(limit * 2, 10)}
        if project_key:
            kwargs["project_key"] = project_key
        hits = await self._memory_service.retrieve(query, **kwargs)
        allowed_cats = {c.lower() for c in categories} if categories else None
        items: list[RetrievedMemoryItem] = []

        for hit in hits:
            rec = getattr(hit, "record", None)
            if rec is None:
                continue
            approval = str(getattr(rec, "approval_status", "approved")).lower()
            if approval not in {"approved", "memoryapprovalstatus.approved"}:
                continue

            cat_raw = getattr(rec, "category", "semantic")
            cat_val = str(cat_raw.value if hasattr(cat_raw, "value") else cat_raw)
            if allowed_cats is not None and cat_val.lower() not in allowed_cats:
                continue

            rec_proj = getattr(rec, "project_key", None)
            if not self._matches_project_scope(rec_proj, project_key):
                continue

            title = str(getattr(rec, "title", "memory")).strip() or "memory"
            content = str(getattr(rec, "content", "")).strip()
            if not content or _contains_secret(title) or _contains_secret(content):
                continue

            score = float(getattr(hit, "score", getattr(hit, "relevance_score", 0.5)))
            if score < self._min_relevance:
                continue

            confidence = float(getattr(rec, "confidence", 0.8))
            rec_prov = getattr(rec, "provenance", None)
            src_type = str(getattr(rec_prov, "source_type", "memory_service"))
            updated_at = getattr(rec, "updated_at", None)
            verified_str = (
                updated_at.date().isoformat() if isinstance(updated_at, datetime) else None
            )

            provenance = ContextProvenance(
                source_type=f"memory_service:{src_type}",
                source_id=str(getattr(rec, "memory_id", title)),
                retrieved_at=now,
                confidence=max(0.0, min(1.0, confidence)),
                relevance_score=round(max(0.0, min(1.0, score)), 4),
                last_verified_at=verified_str,
                user_confirmed=True,
            )
            items.append(
                RetrievedMemoryItem(
                    memory_id=str(getattr(rec, "memory_id", title)),
                    category=cat_val,
                    title=title[:200],
                    content=content[:2000],
                    project_key=rec_proj,
                    provenance=provenance,
                )
            )
        return items

    def _finalize(
        self,
        candidates: list[RetrievedMemoryItem],
        *,
        limit: int,
        elapsed_ms: float,
        degraded: bool,
        error_message: str | None,
    ) -> MemoryRetrievalResult:
        # Sort by relevance, then confidence, then memory_id for determinism.
        candidates.sort(
            key=lambda item: (
                -item.provenance.relevance_score,
                -item.provenance.confidence,
                item.memory_id,
            )
        )

        seen_fingerprints: set[str] = set()
        deduped: list[RetrievedMemoryItem] = []
        dedup_count = 0
        for item in candidates:
            fp = _normalize_fingerprint(item.title, item.content)
            if fp in seen_fingerprints:
                dedup_count += 1
                continue
            seen_fingerprints.add(fp)
            deduped.append(item)

        # Detect conflicts where two distinct entries share the same normalized title/key
        # but hold contradictory content.
        by_title: dict[str, list[RetrievedMemoryItem]] = {}
        for item in deduped:
            norm_title = " ".join(item.title.lower().split())
            by_title.setdefault(norm_title, []).append(item)

        conflicts: list[str] = []
        annotated: list[RetrievedMemoryItem] = []
        for item in deduped:
            norm_title = " ".join(item.title.lower().split())
            group = by_title.get(norm_title, [])
            unique_contents = {" ".join(g.content.lower().split()) for g in group}
            if len(unique_contents) > 1:
                warning = (
                    f"Conflicting stored memories for '{item.title}'; "
                    "verify which value is current."
                )
                if warning not in conflicts:
                    conflicts.append(warning)
                annotated.append(item.model_copy(update={"conflict_warning": warning}))
            else:
                annotated.append(item)

        selected = annotated[: max(0, limit)]
        filtered_out = max(0, len(annotated) - len(selected))
        return MemoryRetrievalResult(
            items=tuple(selected),
            conflicts=tuple(conflicts),
            filtered_out_count=filtered_out,
            deduplicated_count=dedup_count,
            retrieval_ms=round(elapsed_ms, 3),
            degraded=degraded,
            error_message=error_message,
        )

    def retrieve_sync(
        self,
        query: str,
        *,
        categories: Sequence[str] | None = None,
        project_key: str | None = None,
        limit: int | None = None,
    ) -> MemoryRetrievalResult:
        """Synchronous memory retrieval from local personal stores."""
        start = time.perf_counter()
        now = datetime.now(UTC)
        cap = self._default_limit if limit is None else limit
        candidates: list[RetrievedMemoryItem] = []
        degraded = False
        err_msg: str | None = None

        if self._personal_store is not None:
            try:
                candidates.extend(
                    self._collect_from_personal_store(
                        query,
                        categories=categories,
                        project_key=project_key,
                        now=now,
                    )
                )
            except Exception as exc:
                degraded = True
                err_msg = f"PersonalMemoryStore retrieval failed: {exc}"
                logger.warning("%s", err_msg)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return self._finalize(
            candidates,
            limit=cap,
            elapsed_ms=elapsed_ms,
            degraded=degraded,
            error_message=err_msg,
        )

    async def retrieve(
        self,
        query: str,
        *,
        categories: Sequence[str] | None = None,
        project_key: str | None = None,
        limit: int | None = None,
    ) -> MemoryRetrievalResult:
        """Async retrieval merging MemoryService and PersonalMemoryStore with fallback."""
        start = time.perf_counter()
        now = datetime.now(UTC)
        cap = self._default_limit if limit is None else limit
        candidates: list[RetrievedMemoryItem] = []
        errors: list[str] = []

        if self._memory_service is not None:
            try:
                candidates.extend(
                    await self._collect_from_memory_service(
                        query,
                        categories=categories,
                        project_key=project_key,
                        limit=cap,
                        now=now,
                    )
                )
            except Exception as exc:
                msg = f"MemoryService retrieval failed: {exc}"
                errors.append(msg)
                logger.warning("%s", msg)

        if self._personal_store is not None:
            try:
                candidates.extend(
                    self._collect_from_personal_store(
                        query,
                        categories=categories,
                        project_key=project_key,
                        now=now,
                    )
                )
            except Exception as exc:
                msg = f"PersonalMemoryStore retrieval failed: {exc}"
                errors.append(msg)
                logger.warning("%s", msg)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return self._finalize(
            candidates,
            limit=cap,
            elapsed_ms=elapsed_ms,
            degraded=bool(errors),
            error_message="; ".join(errors) if errors else None,
        )