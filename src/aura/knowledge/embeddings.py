"""Pluggable local embedding providers with deterministic offline fallback."""

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

import httpx

_WORD_RE = re.compile(r"[a-z0-9_]{2,}")


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Protocol for converting text chunks and queries into L2-normalized vectors."""

    @property
    def provider_id(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]: ...


def normalize_vector(values: Sequence[float]) -> list[float]:
    """Return L2-normalized float vector (or zero vector if norm is zero)."""
    floats = [float(v) for v in values]
    norm = math.sqrt(sum(v * v for v in floats))
    if norm <= 1e-12:
        return [0.0 for _ in floats]
    inv = 1.0 / norm
    return [v * inv for v in floats]


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute bounded cosine similarity in [0.0, 1.0] for retrieval scoring."""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    raw = dot / (norm_a * norm_b)
    return max(0.0, min(1.0, raw))


class HashedEmbeddingProvider:
    """Deterministic local feature-hashed embedding provider (zero external ML deps)."""

    def __init__(self, *, dimensions: int = 256) -> None:
        if dimensions < 32 or dimensions > 4096:
            raise ValueError("Embedding dimensions must be between 32 and 4096.")
        self._dimensions = dimensions

    @property
    def provider_id(self) -> str:
        return "local_hashed"

    @property
    def model_id(self) -> str:
        return f"hashed_ngram_{self._dimensions}"

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def _embed_single(self, text: str) -> list[float]:
        vec = [0.0] * self._dimensions
        tokens = _WORD_RE.findall(text.lower())
        if not tokens:
            return vec

        features: list[tuple[str, float]] = []
        for tok in tokens:
            features.append((f"w:{tok}", 2.0))
            if len(tok) >= 4:
                padded = f"^{tok}$"
                for i in range(len(padded) - 2):
                    features.append((f"g:{padded[i : i + 3]}", 0.6))
        for i in range(len(tokens) - 1):
            features.append((f"b:{tokens[i]}_{tokens[i + 1]}", 1.25))

        dim = self._dimensions
        for feat, weight in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            raw_int = int.from_bytes(digest[:4], "little")
            bucket = raw_int % dim
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[bucket] += sign * weight

        return normalize_vector(vec)

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_single(t) for t in texts]


class OllamaEmbeddingProvider:
    """Loopback-only Ollama /api/embed client with optional deterministic fallback."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 20.0,
        fallback: HashedEmbeddingProvider | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        from aura.ai.providers.ollama.config import OllamaProviderConfig

        self._model = model
        self._base_url = OllamaProviderConfig(base_url=base_url).base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._fallback = fallback
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._dimensions = fallback.dimensions if fallback is not None else 768

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                trust_env=False,
                follow_redirects=False,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    @property
    def provider_id(self) -> str:
        return "ollama"

    @property
    def model_id(self) -> str:
        return self._model

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            client = self._get_client()
            response = await client.post(
                f"{self._base_url}/api/embed",
                json={"model": self._model, "input": list(texts)},
            )
            response.raise_for_status()
            payload = response.json()
            raw_embeddings = payload.get("embeddings") if isinstance(payload, dict) else None
            if not isinstance(raw_embeddings, list) or len(raw_embeddings) != len(texts):
                raise ValueError("Ollama /api/embed returned malformed embeddings payload.")
            vectors = [normalize_vector(vec) for vec in raw_embeddings]
            if vectors and vectors[0]:
                self._dimensions = len(vectors[0])
            return vectors
        except Exception:
            if self._fallback is not None:
                return await self._fallback.embed_texts(texts)
            raise
