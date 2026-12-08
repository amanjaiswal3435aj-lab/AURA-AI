"""Normalization, duplicate detection, ranking, and summarization for Phase 10 Memory."""

import hashlib
import math
import re
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime

from aura.memory.contracts import (
    MemoryApprovalStatus,
    MemoryOrigin,
    MemoryRecord,
    MemorySearchHit,
    MemorySummaryResult,
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "with",
    }
)


def normalize_memory_text(text: str) -> str:
    """Normalize text for deterministic duplicate comparison."""
    cleaned = " ".join(text.strip().lower().split())
    return re.sub(r"[^a-z0-9\s]+", " ", cleaned).strip()


def tokenize_text(text: str) -> tuple[str, ...]:
    """Extract normalized alphanumeric tokens excluding common stop words."""
    tokens = [tok for tok in _TOKEN_RE.findall(text.lower()) if tok and tok not in _STOPWORDS]
    if tokens:
        return tuple(tokens)
    return tuple(_TOKEN_RE.findall(text.lower()))


def compute_memory_fingerprint(category: str, title: str, content: str) -> str:
    """Compute a stable SHA-256 fingerprint for exact duplicate detection."""
    norm_body = normalize_memory_text(f"{title} {content}")
    payload = f"{category.strip().lower()}::{norm_body}".encode()
    return hashlib.sha256(payload).hexdigest()


def compute_text_similarity(left: str, right: str) -> float:
    """Compute bounded [0.0, 1.0] token similarity combining Jaccard and Dice overlap."""
    left_norm = normalize_memory_text(left)
    right_norm = normalize_memory_text(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    left_set = set(tokenize_text(left_norm))
    right_set = set(tokenize_text(right_norm))
    if not left_set or not right_set:
        return 0.0
    inter = len(left_set & right_set)
    if inter == 0:
        return 0.0
    union = len(left_set | right_set)
    jaccard = inter / union
    dice = (2.0 * inter) / (len(left_set) + len(right_set))
    return round((0.45 * jaccard) + (0.55 * dice), 4)


def score_memory_record(
    record: MemoryRecord,
    *,
    query: str = "",
    fts_boost: float = 0.0,
    now: datetime | None = None,
) -> MemorySearchHit:
    """Score a memory record by relevance, importance, recency, and epistemic confidence."""
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    query_tokens = tuple(dict.fromkeys(tokenize_text(query)))
    haystack_text = " ".join(
        part
        for part in (
            record.title,
            record.content,
            record.summary or "",
            " ".join(record.tags),
            record.project_key or "",
        )
        if part
    )
    haystack_tokens = set(tokenize_text(haystack_text))

    matched_terms: tuple[str, ...] = ()
    if query_tokens:
        matched = tuple(tok for tok in query_tokens if tok in haystack_tokens)
        matched_terms = matched
        lexical_ratio = len(matched) / len(query_tokens)
        phrase_bonus = 0.15 if query.strip().lower() in haystack_text.lower() else 0.0
        relevance = min(1.0, (0.7 * lexical_ratio) + (0.3 * min(1.0, fts_boost)) + phrase_bonus)
    else:
        relevance = 0.5

    ref_time = record.last_accessed_at or record.updated_at or record.created_at
    age_days = max(0.0, (ref_now - ref_time.astimezone(UTC)).total_seconds() / 86400.0)
    # Smooth exponential recency decay (half-life ~30 days) with a small access boost.
    recency = math.exp(-math.log(2.0) * (age_days / 30.0))
    access_bonus = min(0.12, math.log1p(record.access_count) * 0.04)
    recency_score = min(1.0, recency + access_bonus)

    importance_score = max(0.0, min(1.0, float(record.importance)))
    confidence_score = max(0.0, min(1.0, float(record.confidence)))
    origin_bonus = 0.05 if record.origin == MemoryOrigin.EXPLICIT_USER else 0.0

    if query_tokens:
        composite = (
            (0.48 * relevance)
            + (0.24 * importance_score)
            + (0.14 * recency_score)
            + (0.14 * confidence_score)
            + origin_bonus
        )
    else:
        composite = (
            (0.45 * importance_score)
            + (0.30 * recency_score)
            + (0.25 * confidence_score)
            + origin_bonus
        )

    return MemorySearchHit(
        record=record,
        score=round(min(1.0, composite), 4),
        relevance_score=round(relevance, 4),
        importance_score=round(importance_score, 4),
        recency_score=round(recency_score, 4),
        confidence_score=round(confidence_score, 4),
        matched_terms=matched_terms,
    )


def summarize_memories(
    records: Sequence[MemoryRecord],
    *,
    scope_label: str = "all",
    max_highlights: int = 8,
) -> MemorySummaryResult:
    """Build a deterministic, provenance-tagged summary over a collection of memories."""
    items = tuple(records)
    cat_counts = Counter(item.category.value for item in items)
    approved_count = sum(
        1 for item in items if item.approval_status == MemoryApprovalStatus.APPROVED
    )
    pending_count = sum(
        1 for item in items if item.approval_status == MemoryApprovalStatus.PENDING_REVIEW
    )

    if not items:
        return MemorySummaryResult(
            scope_label=scope_label,
            item_count=0,
            approved_count=0,
            pending_count=0,
            category_counts={},
            summary_text=f"No memories found for scope '{scope_label}'.",
            highlights=(),
        )

    ranked = sorted(
        items,
        key=lambda r: (
            r.approval_status == MemoryApprovalStatus.APPROVED,
            r.importance,
            r.confidence,
            r.updated_at,
        ),
        reverse=True,
    )

    highlights: list[str] = []
    for rec in ranked[:max_highlights]:
        origin_tag = rec.origin.value
        conf_tag = f"conf={rec.confidence:.2f}"
        status_tag = rec.approval_status.value
        snippet = (rec.summary or rec.content).strip().replace("\n", " ")
        if len(snippet) > 140:
            snippet = snippet[:137].rstrip() + "..."
        highlights.append(
            f"[{rec.category.value} | {origin_tag} | {status_tag} | {conf_tag}] "
            f"{rec.title}: {snippet}"
        )

    cat_parts = ", ".join(f"{cat}={count}" for cat, count in sorted(cat_counts.items()))
    header = (
        f"Memory summary ({scope_label}): {len(items)} items "
        f"({approved_count} approved, {pending_count} pending review) [{cat_parts}]."
    )
    summary_text = "\n".join([header, *(f"- {line}" for line in highlights)])

    return MemorySummaryResult(
        scope_label=scope_label,
        item_count=len(items),
        approved_count=approved_count,
        pending_count=pending_count,
        category_counts=dict(sorted(cat_counts.items())),
        summary_text=summary_text,
        highlights=tuple(highlights),
    )
