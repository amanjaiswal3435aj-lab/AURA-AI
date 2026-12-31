"""Phase 10 Advanced MemoryService with strict epistemic, retention, and authority controls."""

import asyncio
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from aura.memory.contracts import (
    MemoryApprovalStatus,
    MemoryCategory,
    MemoryConfig,
    MemoryDuplicateMatch,
    MemoryNotFoundError,
    MemoryOrigin,
    MemoryRecord,
    MemorySearchHit,
    MemoryStats,
    MemorySummaryResult,
    MemoryUpdateRequest,
    MemoryValidationError,
    MemoryWriteAuthority,
    MemoryWriteRequest,
    MemoryWriteResult,
    UnauthorizedMemoryUpdateError,
)
from aura.memory.scoring import (
    compute_memory_fingerprint,
    compute_text_similarity,
    score_memory_record,
    summarize_memories,
)
from aura.memory.store import MemoryStore
from aura.storage.database import DatabaseManager

_USER_PRIVILEGED = frozenset({MemoryWriteAuthority.USER_DIRECT, MemoryWriteAuthority.USER_APPROVED})


class MemoryService:
    """Controlled persistent memory engine enforcing provenance, review, and retention."""

    def __init__(
        self,
        database_manager: DatabaseManager,
        config: MemoryConfig | None = None,
    ) -> None:
        self._db = database_manager
        self._config = config or MemoryConfig()
        self._store = MemoryStore(database_manager)
        self._started = False

    @property
    def name(self) -> str:
        """Return lifecycle component name."""
        return "memory_service"

    @property
    def config(self) -> MemoryConfig:
        """Return active MemoryConfig."""
        return self._config

    @property
    def is_started(self) -> bool:
        """Return whether MemoryService lifecycle is active."""
        return self._started

    async def start(self) -> None:
        """Start memory service and sweep expired records when enabled."""
        self._started = True
        if self._config.enable_auto_expiration and self._db.is_started:
            await self.enforce_retention()

    async def stop(self) -> None:
        """Stop memory service cleanly."""
        self._started = False

    def _resolve_default_expiry(
        self,
        category: MemoryCategory,
        approval_status: MemoryApprovalStatus,
        requested: datetime | None,
        now: datetime,
    ) -> datetime | None:
        policy = self._config.retention
        if requested is not None:
            if requested <= now:
                raise MemoryValidationError("expires_at must be in the future.")
            return requested.astimezone(UTC)

        if category == MemoryCategory.WORKING:
            return now + timedelta(hours=policy.working_ttl_hours)

        if approval_status == MemoryApprovalStatus.PENDING_REVIEW:
            return now + timedelta(days=policy.pending_review_ttl_days)

        ttl_map: dict[MemoryCategory, int | None] = {
            MemoryCategory.CONVERSATION: policy.conversation_ttl_days,
            MemoryCategory.EPISODIC: policy.episodic_ttl_days,
            MemoryCategory.SEMANTIC: policy.semantic_ttl_days,
            MemoryCategory.PREFERENCE: policy.preference_ttl_days,
            MemoryCategory.PROCEDURAL: policy.procedural_ttl_days,
            MemoryCategory.PROJECT: policy.project_ttl_days,
        }
        days = ttl_map.get(category)
        return (now + timedelta(days=days)) if days is not None else None

    def _determine_approval_status(self, request: MemoryWriteRequest) -> MemoryApprovalStatus:
        authority = request.authority
        if authority == MemoryWriteAuthority.UNTRUSTED:
            raise UnauthorizedMemoryUpdateError(
                "Untrusted sources cannot create or modify AURA memory."
            )

        if authority == MemoryWriteAuthority.SYSTEM_WORKING:
            if request.category != MemoryCategory.WORKING:
                raise UnauthorizedMemoryUpdateError(
                    "SYSTEM_WORKING authority is restricted to temporary WORKING memory."
                )
            return MemoryApprovalStatus.APPROVED

        if authority == MemoryWriteAuthority.AGENT_PROPOSAL:
            return MemoryApprovalStatus.PENDING_REVIEW

        if request.category == MemoryCategory.WORKING:
            return MemoryApprovalStatus.APPROVED

        if request.origin == MemoryOrigin.TEMPORARY_CONTEXT:
            return MemoryApprovalStatus.PENDING_REVIEW

        is_uncertain = (
            request.origin == MemoryOrigin.INFERRED
            or request.confidence < self._config.retention.min_auto_confidence
            or bool((request.uncertainty_note or "").strip())
        )
        if is_uncertain and authority != MemoryWriteAuthority.USER_APPROVED:
            return MemoryApprovalStatus.PENDING_REVIEW

        return MemoryApprovalStatus.APPROVED

    async def detect_duplicates(
        self,
        *,
        category: MemoryCategory,
        title: str,
        content: str,
    ) -> tuple[MemoryDuplicateMatch, ...]:
        """Detect exact or near-duplicate active memories within a category."""
        fingerprint = compute_memory_fingerprint(category.value, title, content)
        exact = await asyncio.to_thread(self._store.find_by_fingerprint, fingerprint)
        if exact is not None:
            return (
                MemoryDuplicateMatch(
                    existing_record=exact,
                    similarity=1.0,
                    exact_match=True,
                ),
            )

        candidates = await asyncio.to_thread(
            self._store.list_records,
            categories=(category,),
            statuses=(MemoryApprovalStatus.APPROVED, MemoryApprovalStatus.PENDING_REVIEW),
            limit=200,
        )
        probe_text = f"{title} {content}"
        threshold = self._config.retention.duplicate_similarity_threshold
        matches: list[MemoryDuplicateMatch] = []
        for cand in candidates:
            sim = compute_text_similarity(probe_text, f"{cand.title} {cand.content}")
            if sim >= threshold:
                matches.append(
                    MemoryDuplicateMatch(
                        existing_record=cand,
                        similarity=sim,
                        exact_match=False,
                    )
                )
        matches.sort(key=lambda m: m.similarity, reverse=True)
        return tuple(matches)

    async def write_memory(
        self,
        request: MemoryWriteRequest,
        *,
        now: datetime | None = None,
    ) -> MemoryWriteResult:
        """Persist a new memory with authority checks, epistemic gating, and deduplication."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        approval_status = self._determine_approval_status(request)

        origin = request.origin
        if (
            request.category == MemoryCategory.WORKING
            and request.authority == MemoryWriteAuthority.SYSTEM_WORKING
        ):
            origin = MemoryOrigin.TEMPORARY_CONTEXT

        if not request.allow_duplicate:
            dupes = await self.detect_duplicates(
                category=request.category,
                title=request.title,
                content=request.content,
            )
            if dupes:
                top = dupes[0]
                return MemoryWriteResult(
                    record=top.existing_record,
                    created=False,
                    deduplicated=True,
                    duplicate_of_id=top.existing_record.memory_id,
                    requires_user_review=(
                        top.existing_record.approval_status == MemoryApprovalStatus.PENDING_REVIEW
                    ),
                    notice=(
                        f"Skipped duplicate memory (similarity={top.similarity:.2f}) matching "
                        f"{top.existing_record.memory_id}."
                    ),
                )

        expires_at = self._resolve_default_expiry(
            request.category,
            approval_status,
            request.expires_at,
            ref_now,
        )
        fingerprint = compute_memory_fingerprint(
            request.category.value, request.title, request.content
        )
        reviewed_at = ref_now if approval_status == MemoryApprovalStatus.APPROVED else None
        reviewed_by = (
            request.authority.value if approval_status == MemoryApprovalStatus.APPROVED else None
        )

        record = MemoryRecord(
            memory_id=f"mem_{uuid.uuid4().hex[:12]}",
            category=request.category,
            title=request.title,
            content=request.content,
            summary=request.summary,
            normalized_fingerprint=fingerprint,
            origin=origin,
            approval_status=approval_status,
            confidence=request.confidence,
            uncertainty_note=request.uncertainty_note,
            importance=request.importance,
            provenance=request.provenance,
            tags=request.tags,
            session_id=request.session_id or request.provenance.session_id,
            project_key=request.project_key,
            access_count=0,
            created_at=ref_now,
            updated_at=ref_now,
            last_accessed_at=None,
            expires_at=expires_at,
            reviewed_at=reviewed_at,
            reviewed_by=reviewed_by,
        )
        await asyncio.to_thread(self._store.upsert_record, record)
        requires_review = approval_status == MemoryApprovalStatus.PENDING_REVIEW
        notice = (
            "Staged for user review (inferred or unconfirmed memory)."
            if requires_review
            else "Memory saved."
        )
        return MemoryWriteResult(
            record=record,
            created=True,
            deduplicated=False,
            duplicate_of_id=None,
            requires_user_review=requires_review,
            notice=notice,
        )

    async def get_memory(self, memory_id: str) -> MemoryRecord:
        """Retrieve a memory record by ID or raise MemoryNotFoundError."""
        rec = await asyncio.to_thread(self._store.get_by_id, memory_id)
        if rec is None:
            raise MemoryNotFoundError(f"Memory '{memory_id}' not found.")
        return rec

    async def list_memories(
        self,
        *,
        categories: Sequence[MemoryCategory] | None = None,
        statuses: Sequence[MemoryApprovalStatus] | None = None,
        project_key: str | None = None,
        session_id: str | None = None,
        limit: int = 200,
    ) -> tuple[MemoryRecord, ...]:
        """List memories with optional filtering."""
        if self._config.enable_auto_expiration:
            await self.enforce_retention()
        return await asyncio.to_thread(
            self._store.list_records,
            categories=categories,
            statuses=statuses,
            project_key=project_key,
            session_id=session_id,
            limit=limit,
        )

    async def retrieve(
        self,
        query: str = "",
        *,
        categories: Sequence[MemoryCategory] | None = None,
        project_key: str | None = None,
        include_working: bool = False,
        include_pending: bool = False,
        limit: int | None = None,
        now: datetime | None = None,
        record_access: bool = True,
    ) -> tuple[MemorySearchHit, ...]:
        """Retrieve ranked memories; defaults strictly to approved, non-expired memories."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        if self._config.enable_auto_expiration:
            await self.enforce_retention(now=ref_now)

        allowed_statuses = [MemoryApprovalStatus.APPROVED]
        if include_pending:
            allowed_statuses.append(MemoryApprovalStatus.PENDING_REVIEW)

        target_categories = (
            tuple(categories)
            if categories
            else tuple(
                cat for cat in MemoryCategory if include_working or cat != MemoryCategory.WORKING
            )
        )

        candidates = await asyncio.to_thread(
            self._store.list_records,
            categories=target_categories,
            statuses=tuple(allowed_statuses),
            project_key=project_key,
            limit=500,
        )
        active = [rec for rec in candidates if rec.expires_at is None or rec.expires_at > ref_now]

        fts_scores = (
            await asyncio.to_thread(
                self._store.search_fts_scores,
                query,
                limit=100,
                statuses=tuple(allowed_statuses),
            )
            if query.strip()
            else {}
        )

        hits = [
            score_memory_record(
                rec,
                query=query,
                fts_boost=fts_scores.get(rec.memory_id, 0.0),
                now=ref_now,
            )
            for rec in active
        ]
        if query.strip():
            hits = [h for h in hits if h.matched_terms or h.record.memory_id in fts_scores]

        hits.sort(
            key=lambda h: (h.score, h.record.importance, h.record.updated_at),
            reverse=True,
        )
        max_items = limit or self._config.default_retrieval_limit
        selected = tuple(hits[:max_items])

        if record_access and selected:
            await asyncio.to_thread(
                self._store.record_access,
                [h.record.memory_id for h in selected],
                ref_now,
            )
        return selected

    async def build_context_block(
        self,
        query: str,
        *,
        project_key: str | None = None,
        limit: int = 6,
    ) -> str:
        """Build a bounded, provenance-labeled context block of approved memories only."""
        hits = await self.retrieve(
            query,
            project_key=project_key,
            include_working=False,
            include_pending=False,
            limit=limit,
        )
        if not hits:
            return ""
        lines = ["Approved User Memories (verified across sessions):"]
        for hit in hits:
            rec = hit.record
            origin_label = (
                "explicit" if rec.origin == MemoryOrigin.EXPLICIT_USER else rec.origin.value
            )
            lines.append(
                f"- [{rec.category.value} | {origin_label} | conf={rec.confidence:.2f}] "
                f"{rec.title}: {rec.content}"
            )
        return "\n".join(lines)

    async def review_memory(
        self,
        memory_id: str,
        *,
        approve: bool,
        authority: MemoryWriteAuthority,
        reviewer: str = "user",
        confidence: float | None = None,
        clear_uncertainty: bool = False,
        now: datetime | None = None,
    ) -> MemoryRecord:
        """Approve or reject a pending memory record (requires user privilege)."""
        if authority not in _USER_PRIVILEGED:
            raise UnauthorizedMemoryUpdateError(
                "Only user-authorized callers can approve or reject memories."
            )
        existing = await self.get_memory(memory_id)
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        next_status = MemoryApprovalStatus.APPROVED if approve else MemoryApprovalStatus.REJECTED
        next_expires = (
            self._resolve_default_expiry(existing.category, next_status, None, ref_now)
            if approve
            else existing.expires_at
        )
        updated = existing.model_copy(
            update={
                "approval_status": next_status,
                "confidence": confidence if confidence is not None else existing.confidence,
                "uncertainty_note": None if clear_uncertainty else existing.uncertainty_note,
                "expires_at": next_expires,
                "updated_at": ref_now,
                "reviewed_at": ref_now,
                "reviewed_by": reviewer,
            }
        )
        await asyncio.to_thread(self._store.upsert_record, updated)
        return updated

    async def promote_working_memory(
        self,
        memory_id: str,
        *,
        target_category: MemoryCategory,
        authority: MemoryWriteAuthority,
        reviewer: str = "user",
        now: datetime | None = None,
    ) -> MemoryRecord:
        """Explicitly promote temporary working memory into a long-term category."""
        if authority != MemoryWriteAuthority.USER_APPROVED:
            raise UnauthorizedMemoryUpdateError(
                "Promoting temporary working memory requires USER_APPROVED authority."
            )
        if target_category == MemoryCategory.WORKING:
            raise MemoryValidationError("target_category must be a long-term memory category.")

        existing = await self.get_memory(memory_id)
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        next_expires = self._resolve_default_expiry(
            target_category,
            MemoryApprovalStatus.APPROVED,
            None,
            ref_now,
        )
        fingerprint = compute_memory_fingerprint(
            target_category.value, existing.title, existing.content
        )
        updated = existing.model_copy(
            update={
                "category": target_category,
                "origin": MemoryOrigin.EXPLICIT_USER,
                "approval_status": MemoryApprovalStatus.APPROVED,
                "normalized_fingerprint": fingerprint,
                "expires_at": next_expires,
                "updated_at": ref_now,
                "reviewed_at": ref_now,
                "reviewed_by": reviewer,
            }
        )
        await asyncio.to_thread(self._store.upsert_record, updated)
        return updated

    async def update_memory(
        self,
        memory_id: str,
        request: MemoryUpdateRequest,
        *,
        now: datetime | None = None,
    ) -> MemoryRecord:
        """Edit an existing memory record (protected against unauthorized callers)."""
        if request.authority not in _USER_PRIVILEGED:
            raise UnauthorizedMemoryUpdateError(
                "Only user-authorized callers can edit persisted memories."
            )
        existing = await self.get_memory(memory_id)
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)

        next_category = request.category or existing.category
        next_title = request.title.strip() if request.title is not None else existing.title
        next_content = request.content.strip() if request.content is not None else existing.content
        next_uncertainty = (
            None
            if request.clear_uncertainty_note
            else (
                request.uncertainty_note
                if request.uncertainty_note is not None
                else existing.uncertainty_note
            )
        )
        next_expires = (
            None
            if request.clear_expires_at
            else (request.expires_at if request.expires_at is not None else existing.expires_at)
        )
        if next_category == MemoryCategory.WORKING and next_expires is None:
            next_expires = self._resolve_default_expiry(
                MemoryCategory.WORKING, existing.approval_status, None, ref_now
            )

        fingerprint = compute_memory_fingerprint(next_category.value, next_title, next_content)
        updated = existing.model_copy(
            update={
                "category": next_category,
                "title": next_title,
                "content": next_content,
                "summary": request.summary if request.summary is not None else existing.summary,
                "normalized_fingerprint": fingerprint,
                "confidence": (
                    request.confidence if request.confidence is not None else existing.confidence
                ),
                "uncertainty_note": next_uncertainty,
                "importance": (
                    request.importance if request.importance is not None else existing.importance
                ),
                "tags": request.tags if request.tags is not None else existing.tags,
                "project_key": (
                    request.project_key if request.project_key is not None else existing.project_key
                ),
                "expires_at": next_expires,
                "updated_at": ref_now,
                "reviewed_at": ref_now,
                "reviewed_by": request.reviewed_by,
            }
        )
        await asyncio.to_thread(self._store.upsert_record, updated)
        return updated

    async def delete_memory(
        self,
        memory_id: str,
        *,
        authority: MemoryWriteAuthority,
    ) -> bool:
        """Delete a memory permanently (requires user privilege, except working cleanup)."""
        existing = await self.get_memory(memory_id)
        if authority == MemoryWriteAuthority.SYSTEM_WORKING:
            if existing.category != MemoryCategory.WORKING:
                raise UnauthorizedMemoryUpdateError(
                    "SYSTEM_WORKING cannot delete non-working memories."
                )
        elif authority not in _USER_PRIVILEGED:
            raise UnauthorizedMemoryUpdateError(
                "Only user-authorized callers can delete persisted memories."
            )
        return await asyncio.to_thread(self._store.delete_by_id, memory_id)

    async def enforce_retention(
        self,
        *,
        now: datetime | None = None,
        purge_expired: bool = False,
    ) -> int:
        """Mark expired memories and optionally purge expired records."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        marked = await asyncio.to_thread(self._store.mark_expired, ref_now)
        if purge_expired:
            await asyncio.to_thread(
                self._store.purge_statuses,
                (MemoryApprovalStatus.EXPIRED,),
            )
        return marked

    async def summarize(
        self,
        *,
        category: MemoryCategory | None = None,
        project_key: str | None = None,
        include_pending: bool = False,
        include_working: bool = False,
    ) -> MemorySummaryResult:
        """Produce a deterministic summary across matching memories."""
        statuses = (
            (MemoryApprovalStatus.APPROVED, MemoryApprovalStatus.PENDING_REVIEW)
            if include_pending
            else (MemoryApprovalStatus.APPROVED,)
        )
        target_categories = (
            (category,)
            if category is not None
            else tuple(
                cat for cat in MemoryCategory if include_working or cat != MemoryCategory.WORKING
            )
        )
        records = await self.list_memories(
            categories=target_categories,
            statuses=statuses,
            project_key=project_key,
            limit=300,
        )
        scope = category.value if category else (project_key or "all")
        return summarize_memories(records, scope_label=scope)

    async def get_stats(self) -> MemoryStats:
        """Return aggregate memory statistics."""
        if self._config.enable_auto_expiration:
            await self.enforce_retention()
        return await asyncio.to_thread(self._store.get_stats)

    async def export_memories(
        self,
        *,
        export_format: str = "json",
        categories: Sequence[MemoryCategory] | None = None,
        include_pending: bool = False,
        include_rejected: bool = False,
    ) -> str:
        """Export memories as portable JSON or Markdown for user inspection and backup."""
        fmt = export_format.strip().lower()
        if fmt not in {"json", "markdown", "md"}:
            raise MemoryValidationError(f"Unsupported export format: {export_format}")

        statuses = [MemoryApprovalStatus.APPROVED]
        if include_pending:
            statuses.append(MemoryApprovalStatus.PENDING_REVIEW)
        if include_rejected:
            statuses.append(MemoryApprovalStatus.REJECTED)

        records = await self.list_memories(
            categories=categories,
            statuses=tuple(statuses),
            limit=self._config.max_export_items,
        )
        if fmt == "json":
            payload = {
                "exported_at": datetime.now(UTC).isoformat(),
                "count": len(records),
                "memories": [rec.model_dump(mode="json") for rec in records],
            }
            return json.dumps(payload, indent=2, sort_keys=True)

        lines = [
            "# AURA AI Memory Export",
            f"- Exported at: {datetime.now(UTC).isoformat()}",
            f"- Total items: {len(records)}",
            "",
        ]
        for rec in records:
            lines.append(f"## [{rec.category.value}] {rec.title}")
            lines.append(
                f"- ID: `{rec.memory_id}` | Status: `{rec.approval_status.value}` | "
                f"Origin: `{rec.origin.value}` | Confidence: `{rec.confidence:.2f}` | "
                f"Importance: `{rec.importance:.2f}`"
            )
            lines.append(
                f"- Source: `{rec.provenance.source_type}`"
                + (f" (`{rec.provenance.source_id}`)" if rec.provenance.source_id else "")
            )
            if rec.uncertainty_note:
                lines.append(f"- Uncertainty: {rec.uncertainty_note}")
            if rec.tags:
                lines.append(f"- Tags: {', '.join(rec.tags)}")
            lines.append("")
            lines.append(rec.content)
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"
