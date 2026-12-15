"""Section 6 Pillar 1: Deep Web Research Engine with cross-source fact verification."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from html import unescape
from urllib.parse import quote_plus, urljoin

import httpx
from pydantic import BaseModel, ConfigDict, Field

from aura.browser.contracts import (
    UNTRUSTED_WEB_NOTICE,
    BrowserConfig,
    BrowserSecurityError,
    CitationRecord,
    PageSnapshot,
    SearchResultItem,
    VerificationReport,
)
from aura.browser.research import (
    build_citation,
    summarize_page_text,
    verify_research_result,
)
from aura.browser.untrusted import (
    compute_content_digest,
    extract_visible_text_from_html,
    fence_untrusted_web_content,
    sanitize_untrusted_text,
)
from aura.browser.url_security import (
    extract_domain,
    is_url_allowed,
    validate_and_normalize_url,
)

logger = logging.getLogger("aura.browser.deep_research")

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{2,}")
_NUMBER_RE = re.compile(r"(?:[$€£₹]\s*)?\d+(?:[.,]\d+)?%?")
_HREF_LINK_RE = re.compile(
    r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")

_NEGATION_WORDS = frozenset(
    {
        "no",
        "not",
        "never",
        "none",
        "cannot",
        "cant",
        "can't",
        "doesnt",
        "doesn't",
        "dont",
        "don't",
        "isnt",
        "isn't",
        "arent",
        "aren't",
        "wont",
        "won't",
        "without",
        "false",
        "failed",
        "impossible",
        "unsupported",
    }
)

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
        "when",
        "where",
        "which",
        "while",
        "been",
        "being",
        "than",
        "then",
        "there",
        "these",
        "those",
        "very",
        "only",
        "over",
        "such",
        "each",
        "some",
        "most",
        "show",
        "shows",
        "using",
        "used",
    }
)

SearchProvider = Callable[[str, int], Awaitable[Sequence[SearchResultItem]]]
PageFetcher = Callable[[str], Awaitable[tuple[str, str, int | None, str | None]]]


class ClaimVerificationStatus(StrEnum):
    """Cross-source verification classification for an extracted factual claim."""

    CORROBORATED = "corroborated"
    SINGLE_SOURCE = "single_source"
    CONFLICTING = "conflicting"


class VerifiedClaim(BaseModel):
    """One factual claim evaluated across retrieved web sources."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: str = Field(min_length=2, max_length=32)
    statement: str = Field(min_length=1, max_length=600)
    status: ClaimVerificationStatus
    supporting_citations: tuple[str, ...] = ()
    conflicting_citations: tuple[str, ...] = ()
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str = Field(min_length=1, max_length=500)


class DeepResearchSource(BaseModel):
    """One sanitized and cited source included in a DeepResearchReport."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    citation: CitationRecord
    query_origin: str
    summary: str
    fenced_excerpt: str
    injection_warnings: tuple[str, ...] = ()


class DeepResearchReport(BaseModel):
    """Structured multi-source research output with citations and claim verification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    topic: str = Field(min_length=1, max_length=400)
    queries_executed: tuple[str, ...] = ()
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    executive_summary: str
    key_findings: tuple[str, ...] = ()
    verified_claims: tuple[VerifiedClaim, ...] = ()
    sources: tuple[DeepResearchSource, ...] = ()
    citations: tuple[CitationRecord, ...] = ()
    verification: VerificationReport
    skipped_urls: tuple[str, ...] = ()
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE


def generate_research_subqueries(
    topic: str,
    *,
    extra_queries: Sequence[str] = (),
    max_queries: int = 4,
) -> tuple[str, ...]:
    """Generate deterministic, deduplicated sub-queries for multi-angle web research."""
    cleaned_topic = " ".join((topic or "").split()).strip()
    if not cleaned_topic:
        raise ValueError("Research topic must be a non-empty string.")

    candidates: list[str] = [cleaned_topic]
    for item in extra_queries:
        norm = " ".join((item or "").split()).strip()
        if norm:
            candidates.append(norm)

    candidates.extend(
        [
            f"{cleaned_topic} specifications benchmarks data",
            f"{cleaned_topic} comparison limitations risks",
            f"{cleaned_topic} official documentation overview",
        ]
    )

    deduped: list[str] = []
    seen: set[str] = set()
    limit = max(1, min(int(max_queries), 8))
    for query in candidates:
        key = query.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(query)
        if len(deduped) >= limit:
            break
    return tuple(deduped)


def _extract_candidate_claims(text: str, *, max_claims: int = 8) -> tuple[str, ...]:
    """Extract clean, factual-length sentences from sanitized source text."""
    claims: list[str] = []
    seen: set[str] = set()
    for raw in _SENTENCE_SPLIT_RE.split(text or ""):
        sentence = " ".join(raw.split()).strip(" -*\t")
        if len(sentence) < 28 or len(sentence) > 360:
            continue
        if sentence.endswith("?"):
            continue
        key = sentence.lower()
        if key in seen:
            continue
        seen.add(key)
        claims.append(sentence)
        if len(claims) >= max_claims:
            break
    return tuple(claims)


def _claim_signature(sentence: str) -> tuple[frozenset[str], frozenset[str], bool]:
    """Return (content_tokens, normalized_numbers, has_negation) for claim comparison."""
    lowered = sentence.lower()
    raw_words = re.findall(r"[a-zA-Z0-9']+", lowered)
    has_negation = any(word in _NEGATION_WORDS for word in raw_words)

    tokens = frozenset(
        tok.lower()
        for tok in _WORD_RE.findall(lowered)
        if tok.lower() not in _STOPWORDS and tok.lower() not in _NEGATION_WORDS
    )
    numbers = frozenset(
        re.sub(r"\s+", "", num).replace(",", "") for num in _NUMBER_RE.findall(lowered)
    )
    return tokens, numbers, has_negation


def verify_claims_across_sources(
    snapshots_with_citations: Sequence[tuple[PageSnapshot, CitationRecord]],
    *,
    max_claims: int = 12,
) -> tuple[VerifiedClaim, ...]:
    """Cross-check extracted claims across sources to flag corroboration and conflicts."""
    extracted: list[tuple[CitationRecord, str, frozenset[str], frozenset[str], bool]] = []
    for snapshot, citation in snapshots_with_citations:
        for sentence in _extract_candidate_claims(snapshot.text, max_claims=6):
            tokens, numbers, has_negation = _claim_signature(sentence)
            if len(tokens) < 3:
                continue
            extracted.append((citation, sentence, tokens, numbers, has_negation))

    consumed_indices: set[int] = set()
    verified_claims: list[VerifiedClaim] = []

    for idx, (base_cit, base_sentence, base_tokens, base_nums, base_neg) in enumerate(extracted):
        if idx in consumed_indices:
            continue
        consumed_indices.add(idx)

        supporting: list[str] = [base_cit.citation_id]
        supporting_domains: set[str] = {base_cit.domain}
        conflicting: list[str] = []
        conflict_reasons: list[str] = []

        for jdx in range(idx + 1, len(extracted)):
            if jdx in consumed_indices:
                continue
            other_cit, _other_sentence, other_tokens, other_nums, other_neg = extracted[jdx]
            if other_cit.citation_id == base_cit.citation_id:
                continue

            shared = base_tokens & other_tokens
            union = base_tokens | other_tokens
            if not union:
                continue
            jaccard = len(shared) / len(union)
            if len(shared) < 3 or jaccard < 0.32:
                continue

            consumed_indices.add(jdx)
            numeric_conflict = bool(base_nums and other_nums and base_nums != other_nums)
            polarity_conflict = base_neg != other_neg

            if numeric_conflict or polarity_conflict:
                if other_cit.citation_id not in conflicting:
                    conflicting.append(other_cit.citation_id)
                if numeric_conflict:
                    left_vals = ", ".join(sorted(base_nums))
                    right_vals = ", ".join(sorted(other_nums))
                    conflict_reasons.append(
                        f"Numeric mismatch ({left_vals} vs {right_vals}) "
                        f"with {other_cit.citation_id}"
                    )
                if polarity_conflict:
                    conflict_reasons.append(
                        f"Polarity/negation disagreement with {other_cit.citation_id}"
                    )
            else:
                if other_cit.citation_id not in supporting:
                    supporting.append(other_cit.citation_id)
                supporting_domains.add(other_cit.domain)

        if conflicting:
            status = ClaimVerificationStatus.CONFLICTING
            confidence = 0.35
            rationale = "; ".join(dict.fromkeys(conflict_reasons))
        elif len(supporting) >= 2:
            status = ClaimVerificationStatus.CORROBORATED
            domain_bonus = 0.05 if len(supporting_domains) >= 2 else 0.0
            confidence = min(0.95, round(0.70 + 0.08 * len(supporting) + domain_bonus, 2))
            rationale = (
                f"Corroborated across {len(supporting)} sources "
                f"({len(supporting_domains)} domain(s)): {', '.join(supporting)}."
            )
        else:
            status = ClaimVerificationStatus.SINGLE_SOURCE
            confidence = 0.55
            rationale = f"Reported by single source {base_cit.citation_id} ({base_cit.domain})."

        verified_claims.append(
            VerifiedClaim(
                claim_id=f"C{len(verified_claims) + 1}",
                statement=base_sentence,
                status=status,
                supporting_citations=tuple(supporting),
                conflicting_citations=tuple(conflicting),
                confidence=confidence,
                rationale=rationale,
            )
        )

    # Prioritize conflicts and corroborated claims first, then single-source claims
    priority_order = {
        ClaimVerificationStatus.CONFLICTING: 0,
        ClaimVerificationStatus.CORROBORATED: 1,
        ClaimVerificationStatus.SINGLE_SOURCE: 2,
    }
    ordered = sorted(
        verified_claims,
        key=lambda claim: (priority_order[claim.status], -claim.confidence, claim.claim_id),
    )[: max(1, max_claims)]

    # Re-index claim IDs sequentially after prioritization
    return tuple(
        claim.model_copy(update={"claim_id": f"C{new_idx}"})
        for new_idx, claim in enumerate(ordered, start=1)
    )


class DeepWebResearchEngine:
    """Multi-query parallel research engine with allowlist, SSRF, and cross-source verification."""

    def __init__(
        self,
        config: BrowserConfig,
        *,
        search_provider: SearchProvider | None = None,
        page_fetcher: PageFetcher | None = None,
        max_concurrency: int = 4,
        request_timeout_seconds: float | None = None,
        max_redirects: int = 5,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1.")
        self._config = config
        self._search_provider = search_provider
        self._page_fetcher = page_fetcher
        self._max_concurrency = min(int(max_concurrency), 12)
        self._timeout_seconds = (
            float(request_timeout_seconds)
            if request_timeout_seconds is not None
            else float(config.navigation_timeout_seconds)
        )
        self._max_redirects = max(0, min(int(max_redirects), 10))

    @property
    def config(self) -> BrowserConfig:
        """Return the immutable BrowserConfig governing domain and text limits."""
        return self._config

    def _validate_url(self, raw_url: str) -> str:
        return validate_and_normalize_url(
            raw_url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
        )

    async def _http_fetch_validated(
        self,
        url: str,
        *,
        client: httpx.AsyncClient,
        enforce_allowlist: bool = True,
    ) -> tuple[str, str, int | None, str | None]:
        """Fetch a URL while validating every redirect hop against BrowserConfig policy."""
        current_url = self._validate_url(url) if enforce_allowlist else url

        for _hop in range(self._max_redirects + 1):
            response = await client.get(current_url, follow_redirects=False)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location", "").strip()
                if not location:
                    raise BrowserSecurityError(
                        f"Redirect from '{current_url}' did not specify a Location header."
                    )
                next_url = urljoin(current_url, location)
                current_url = self._validate_url(next_url) if enforce_allowlist else next_url
                continue

            content_type = response.headers.get("content-type")
            max_bytes = min(self._config.max_download_bytes, 4 * 1024 * 1024)
            body_bytes = response.content[:max_bytes]
            encoding = response.encoding or "utf-8"
            body_text = body_bytes.decode(encoding, errors="replace")
            return current_url, body_text, response.status_code, content_type

        raise BrowserSecurityError(
            f"Exceeded maximum redirect hops ({self._max_redirects}) for '{url}'."
        )

    async def _default_search(
        self,
        query: str,
        limit: int,
        *,
        client: httpx.AsyncClient,
    ) -> list[SearchResultItem]:
        """Query the configured search template and filter extracted links by allowlist."""
        search_url = self._config.search_engine_url_template.format(query=quote_plus(query))
        _final, html, _status, _ctype = await self._http_fetch_validated(
            search_url,
            client=client,
            enforce_allowlist=False,
        )
        items: list[SearchResultItem] = []
        seen_urls: set[str] = set()
        for raw_href, raw_label in _HREF_LINK_RE.findall(html):
            href = unescape(raw_href).strip()
            if not href.startswith(("http://", "https://")):
                continue
            ok, _reason = is_url_allowed(
                href,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            if not ok:
                continue
            normalized = self._validate_url(href)
            if normalized in seen_urls:
                continue
            seen_urls.add(normalized)
            title = " ".join(unescape(_TAG_STRIP_RE.sub(" ", raw_label)).split()).strip()
            items.append(
                SearchResultItem(
                    rank=len(items) + 1,
                    title=title or extract_domain(normalized),
                    url=normalized,
                    domain=extract_domain(normalized),
                    snippet="",
                )
            )
            if len(items) >= limit:
                break
        return items

    async def _fetch_snapshot(
        self,
        url: str,
        *,
        index: int,
        client: httpx.AsyncClient,
        semaphore: asyncio.Semaphore,
    ) -> PageSnapshot:
        """Fetch, validate, sanitize, and fence a single web page under concurrency bounds."""
        validated_url = self._validate_url(url)
        async with semaphore:
            if self._page_fetcher is not None:
                final_raw, raw_body, status_code, content_type = await self._page_fetcher(
                    validated_url
                )
                final_url = self._validate_url(final_raw)
            else:
                final_url, raw_body, status_code, content_type = await self._http_fetch_validated(
                    validated_url,
                    client=client,
                    enforce_allowlist=True,
                )

        ctype_low = (content_type or "").lower()
        looks_html = "html" in ctype_low or any(
            marker in raw_body[:512].lower() for marker in ("<html", "<body", "<title", "<p>")
        )
        if looks_html:
            title, clean_text, warnings = extract_visible_text_from_html(
                raw_body,
                max_chars=self._config.max_page_text_chars,
            )
        else:
            title = extract_domain(final_url)
            clean_text, warnings = sanitize_untrusted_text(
                raw_body,
                max_chars=self._config.max_page_text_chars,
            )

        digest = compute_content_digest(clean_text or final_url)
        fenced = fence_untrusted_web_content(
            clean_text,
            source_url=final_url,
            label="DEEP_RESEARCH_SOURCE",
        )
        return PageSnapshot(
            tab_id=f"research-{index}",
            url=validated_url,
            final_url=final_url,
            title=title or extract_domain(final_url),
            status_code=status_code,
            content_type=content_type,
            text=clean_text,
            fenced_text=fenced,
            text_digest=digest,
            injection_warnings=warnings,
        )

    async def research(
        self,
        topic: str,
        *,
        queries: Sequence[str] = (),
        seed_urls: Sequence[str] = (),
        max_queries: int = 3,
        max_sources: int = 6,
        max_results_per_query: int = 5,
        max_claims: int = 12,
    ) -> DeepResearchReport:
        """Run multi-query search, parallel fetch, claim verification, and citations."""
        executed_queries = generate_research_subqueries(
            topic,
            extra_queries=queries,
            max_queries=max_queries,
        )
        source_cap = max(1, min(int(max_sources), 20))
        results_per_query = max(1, min(int(max_results_per_query), 10))
        semaphore = asyncio.Semaphore(self._max_concurrency)

        candidate_origins: dict[str, str] = {}
        skipped_urls: list[str] = []

        def _register_candidate(raw_url: str, origin: str) -> None:
            ok, reason = is_url_allowed(
                raw_url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            if not ok:
                skipped_urls.append(f"{raw_url} ({reason})")
                return
            normalized = self._validate_url(raw_url)
            if normalized not in candidate_origins:
                candidate_origins[normalized] = origin

        for seed in seed_urls:
            _register_candidate(seed, "seed_url")

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout_seconds),
            headers={"User-Agent": "AURA-AI-DeepResearch/1.0"},
        ) as client:
            if len(candidate_origins) < source_cap:

                async def _run_query(q: str) -> tuple[str, Sequence[SearchResultItem]]:
                    async with semaphore:
                        if self._search_provider is not None:
                            return q, await self._search_provider(q, results_per_query)
                        return q, await self._default_search(q, results_per_query, client=client)

                search_outcomes = await asyncio.gather(
                    *(_run_query(q) for q in executed_queries),
                    return_exceptions=True,
                )
                for q, outcome in zip(executed_queries, search_outcomes, strict=True):
                    if isinstance(outcome, BaseException):
                        logger.warning("Deep research query '%s' failed: %s", q, outcome)
                        skipped_urls.append(f"query:{q} ({outcome})")
                        continue
                    _query_text, items = outcome
                    for item in items:
                        _register_candidate(item.url, q)

            selected_urls = list(candidate_origins.items())[:source_cap]
            fetch_outcomes = await asyncio.gather(
                *(
                    self._fetch_snapshot(
                        url,
                        index=idx,
                        client=client,
                        semaphore=semaphore,
                    )
                    for idx, (url, _origin) in enumerate(selected_urls, start=1)
                ),
                return_exceptions=True,
            )

        snapshots_with_citations: list[tuple[PageSnapshot, CitationRecord]] = []
        research_sources: list[DeepResearchSource] = []
        visited_urls: list[str] = []

        for (url, origin), outcome in zip(selected_urls, fetch_outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning("Deep research fetch failed for '%s': %s", url, outcome)
                skipped_urls.append(f"{url} ({outcome})")
                continue
            citation = build_citation(outcome, index=len(snapshots_with_citations) + 1)
            source_summary = summarize_page_text(
                outcome.text,
                title=outcome.title,
                query=topic,
                max_bullets=3,
                max_chars=900,
            )
            fenced_excerpt = fence_untrusted_web_content(
                citation.excerpt,
                source_url=citation.url,
                label="SOURCE_EXCERPT",
            )
            snapshots_with_citations.append((outcome, citation))
            visited_urls.append(outcome.final_url)
            research_sources.append(
                DeepResearchSource(
                    citation=citation,
                    query_origin=origin,
                    summary=source_summary,
                    fenced_excerpt=fenced_excerpt,
                    injection_warnings=outcome.injection_warnings,
                )
            )

        citations = tuple(cit for _snap, cit in snapshots_with_citations)
        verified_claims = verify_claims_across_sources(
            snapshots_with_citations,
            max_claims=max_claims,
        )

        key_findings: list[str] = []
        for claim in verified_claims[:6]:
            tag = claim.status.value.upper()
            cites = " ".join(claim.supporting_citations + claim.conflicting_citations)
            key_findings.append(f"[{tag}] {claim.statement} {cites}".strip())

        corroborated_count = sum(
            1 for c in verified_claims if c.status is ClaimVerificationStatus.CORROBORATED
        )
        conflicting_count = sum(
            1 for c in verified_claims if c.status is ClaimVerificationStatus.CONFLICTING
        )
        single_count = sum(
            1 for c in verified_claims if c.status is ClaimVerificationStatus.SINGLE_SOURCE
        )

        if citations:
            cite_refs = " ".join(c.citation_id for c in citations)
            executive_summary = (
                f"Synthesized {len(citations)} verified source(s) across "
                f"{len(executed_queries)} query angle(s) for '{topic}' ({cite_refs}). "
                f"Cross-source verification identified {corroborated_count} corroborated claim(s), "
                f"{conflicting_count} conflicting claim(s), "
                f"and {single_count} single-source claim(s)."
            )
        else:
            executive_summary = (
                f"No permitted sources could be retrieved for '{topic}'. "
                f"Skipped {len(skipped_urls)} candidate URL(s)."
            )

        verification = verify_research_result(
            executive_summary,
            citations,
            visited_urls,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
        )

        return DeepResearchReport(
            topic=topic.strip(),
            queries_executed=executed_queries,
            executive_summary=executive_summary,
            key_findings=tuple(key_findings),
            verified_claims=verified_claims,
            sources=tuple(research_sources),
            citations=citations,
            verification=verification,
            skipped_urls=tuple(skipped_urls),
            untrusted_notice=UNTRUSTED_WEB_NOTICE,
        )
