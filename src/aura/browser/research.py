"""Extractive page summarization, citation generation, and result verification."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime

from aura.browser.contracts import (
    CitationRecord,
    PageSnapshot,
    VerificationReport,
)
from aura.browser.url_security import extract_domain, is_url_allowed

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD_RE = re.compile(r"[a-zA-Z0-9]{3,}")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "with",
        "this",
        "from",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "not",
        "but",
        "you",
        "your",
        "can",
        "will",
        "into",
        "about",
        "more",
        "also",
        "their",
        "they",
        "them",
        "its",
        "our",
    }
)


def summarize_page_text(
    text: str,
    *,
    title: str = "",
    query: str = "",
    max_bullets: int = 5,
    max_chars: int = 2000,
) -> str:
    """Produce a deterministic extractive summary grounded strictly in page text."""
    cleaned = (text or "").strip()
    if not cleaned:
        return f"No extractable text was found on '{title or 'page'}'."

    raw_sentences = [
        segment.strip()
        for segment in _SENTENCE_SPLIT_RE.split(cleaned)
        if len(segment.strip()) >= 20
    ]
    if not raw_sentences:
        snippet = cleaned[: min(len(cleaned), max_chars)]
        return f"- {snippet}"

    query_terms = {tok.lower() for tok in _WORD_RE.findall(query) if tok.lower() not in _STOPWORDS}
    term_freq: dict[str, int] = {}
    for sentence in raw_sentences[:200]:
        for tok in _WORD_RE.findall(sentence):
            low = tok.lower()
            if low not in _STOPWORDS:
                term_freq[low] = term_freq.get(low, 0) + 1

    scored: list[tuple[float, int, str]] = []
    seen_norm: set[str] = set()
    for idx, sentence in enumerate(raw_sentences[:200]):
        norm_key = sentence.lower()
        if norm_key in seen_norm:
            continue
        seen_norm.add(norm_key)
        words = [tok.lower() for tok in _WORD_RE.findall(sentence)]
        if not words:
            continue
        freq_score = sum(term_freq.get(w, 0) for w in words) / max(len(words), 1)
        query_bonus = sum(3.0 for w in set(words) if w in query_terms)
        lead_bonus = 1.5 if idx < 3 else 0.0
        scored.append((freq_score + query_bonus + lead_bonus, idx, sentence))

    top = sorted(scored, key=lambda item: (-item[0], item[1]))[: max(1, max_bullets)]
    ordered = sorted(top, key=lambda item: item[1])

    bullets: list[str] = []
    total = 0
    for _score, _idx, sentence in ordered:
        trimmed = sentence if len(sentence) <= 320 else sentence[:317] + "..."
        line = f"- {trimmed}"
        if total + len(line) + 1 > max_chars and bullets:
            break
        bullets.append(line)
        total += len(line) + 1
    return "\n".join(bullets)


def build_citation(
    snapshot: PageSnapshot,
    *,
    index: int,
    excerpt_chars: int = 240,
) -> CitationRecord:
    """Create a verifiable CitationRecord anchored to a fetched PageSnapshot."""
    excerpt = snapshot.text[:excerpt_chars].strip()
    if len(snapshot.text) > excerpt_chars:
        excerpt = excerpt.rstrip() + "..."
    return CitationRecord(
        citation_id=f"[{index}]",
        title=snapshot.title or extract_domain(snapshot.final_url) or snapshot.final_url,
        url=snapshot.final_url,
        domain=extract_domain(snapshot.final_url),
        retrieved_at=snapshot.extracted_at or datetime.now(UTC),
        content_digest=snapshot.text_digest,
        excerpt=excerpt,
        verified=bool(snapshot.final_url and snapshot.text_digest),
    )


def verify_research_result(
    summary: str,
    citations: Sequence[CitationRecord],
    visited_urls: Sequence[str],
    *,
    allowed_domains: Sequence[str] = (),
    blocked_domains: Sequence[str] = (),
    allow_http: bool = False,
) -> VerificationReport:
    """Verify citation integrity, URL authorization, and non-empty grounded outputs."""
    issues: list[str] = []
    visited_set = set(visited_urls)
    valid_count = 0

    if not summary.strip():
        issues.append("Research summary is empty.")

    if not citations:
        issues.append("No citations were collected for the research output.")

    seen_ids: set[str] = set()
    for citation in citations:
        item_ok = True
        if citation.citation_id in seen_ids:
            issues.append(f"Duplicate citation identifier '{citation.citation_id}'.")
            item_ok = False
        seen_ids.add(citation.citation_id)

        if citation.url not in visited_set:
            issues.append(f"Citation {citation.citation_id} URL was not visited: '{citation.url}'.")
            item_ok = False

        if allowed_domains:
            ok, reason = is_url_allowed(
                citation.url,
                allowed_domains=allowed_domains,
                blocked_domains=blocked_domains,
                allow_http=allow_http,
            )
            if not ok:
                issues.append(f"Citation {citation.citation_id} failed URL check: {reason}")
                item_ok = False

        if len(citation.content_digest) < 16:
            issues.append(f"Citation {citation.citation_id} is missing a valid content digest.")
            item_ok = False

        if item_ok:
            valid_count += 1

    return VerificationReport(
        verified=(len(issues) == 0 and valid_count > 0),
        checked_sources=len(visited_set),
        valid_citations=valid_count,
        issues=tuple(issues),
    )
