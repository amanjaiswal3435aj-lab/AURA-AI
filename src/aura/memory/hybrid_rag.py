"""Hybrid Local RAG (Vector + BM25) with incremental indexing and chunk citations."""

from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_SUPPORTED_TEXT_EXTS = {
    ".txt",
    ".md",
    ".markdown",
    ".py",
    ".ps1",
    ".js",
    ".ts",
    ".json",
    ".toml",
    ".yaml",
    ".yml",
    ".sql",
    ".csv",
    ".log",
}


def _tokenize(text: str) -> list[str]:
    return [tok.lower() for tok in _TOKEN_RE.findall(text) if len(tok) > 1 or tok.isdigit()]


def _vectorize(tokens: Sequence[str], dims: int = 256) -> dict[int, float]:
    if not tokens:
        return {}
    vec: dict[int, float] = {}
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest, "little") % dims
        sign = 1.0 if (digest[0] & 1) == 0 else -1.0
        vec[idx] = vec.get(idx, 0.0) + sign
    norm = math.sqrt(sum(val * val for val in vec.values()))
    if norm > 0.0:
        for idx in list(vec.keys()):
            vec[idx] /= norm
    return vec


def _cosine_similarity(a: dict[int, float], b: dict[int, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(val * b.get(idx, 0.0) for idx, val in a.items())


@dataclass(frozen=True, slots=True)
class ChunkCitation:
    """Source citation for a retrieved document chunk."""

    file_path: str
    page_number: int | None = None
    start_line: int = 1
    end_line: int = 1

    def format_citation(self) -> str:
        loc = (
            f"L{self.start_line}"
            if self.start_line == self.end_line
            else (f"L{self.start_line}-L{self.end_line}")
        )
        if self.page_number is not None:
            return f"{self.file_path} (p.{self.page_number}, {loc})"
        return f"{self.file_path} ({loc})"


@dataclass(frozen=True, slots=True)
class DocumentChunk:
    """Indexed text chunk paired with provenance citation metadata."""

    chunk_id: str
    content: str
    citation: ChunkCitation
    content_hash: str


@dataclass(frozen=True, slots=True)
class RagSearchResult:
    """Scored retrieval hit returned by HybridLocalRagIndex."""

    chunk: DocumentChunk
    score: float
    bm25_score: float
    vector_score: float

    @property
    def citation(self) -> ChunkCitation:
        return self.chunk.citation


@dataclass(slots=True)
class _IndexedFileRecord:
    mtime_ns: int
    content_hash: str
    chunk_ids: list[str] = field(default_factory=list)


def _extract_pages_for_file(path: Path) -> list[tuple[int | None, str]]:
    """Return list of (page_number, text_with_newlines) segments for a supported file."""
    ext = path.suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore[import-not-found]

            reader = PdfReader(str(path))
            pages: list[tuple[int | None, str]] = []
            for idx, page in enumerate(reader.pages, start=1):
                txt = page.extract_text() or ""
                if txt.strip():
                    pages.append((idx, txt))
            return pages
        except ImportError:
            raw = path.read_bytes().decode("utf-8", errors="ignore")
            return [(1, raw)] if raw.strip() else []

    if ext == ".docx":
        try:
            import docx  # type: ignore[import-not-found]

            doc = docx.Document(str(path))
            lines = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
            joined = "\n".join(lines)
            return [(None, joined)] if joined.strip() else []
        except ImportError:
            raw = path.read_bytes().decode("utf-8", errors="ignore")
            return [(None, raw)] if raw.strip() else []

    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore[import-not-found]

            wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
            sheets: list[tuple[int | None, str]] = []
            for sheet_idx, sheet_name in enumerate(wb.sheetnames, start=1):
                ws = wb[sheet_name]
                rows_txt: list[str] = [f"Sheet: {sheet_name}"]
                for row in ws.iter_rows(values_only=True):
                    cells = [str(c) for c in row if c is not None and str(c).strip()]
                    if cells:
                        rows_txt.append(" | ".join(cells))
                if len(rows_txt) > 1:
                    sheets.append((sheet_idx, "\n".join(rows_txt)))
            wb.close()
            return sheets
        except ImportError:
            return []

    if ext in _SUPPORTED_TEXT_EXTS:
        text = path.read_text(encoding="utf-8", errors="replace")
        return [(None, text)] if text.strip() else []

    return []


class HybridLocalRagIndex:
    """Local hybrid Vector + BM25 index with incremental file updates and citations."""

    def __init__(
        self,
        *,
        chunk_lines: int = 18,
        overlap_lines: int = 4,
        alpha: float = 0.45,
    ) -> None:
        self._chunk_lines = max(1, chunk_lines)
        self._overlap_lines = max(0, min(overlap_lines, self._chunk_lines - 1))
        self._alpha = max(0.0, min(1.0, alpha))
        self._lock = threading.RLock()
        self._chunks: dict[str, DocumentChunk] = {}
        self._chunk_order: list[str] = []
        self._tokens_by_id: dict[str, list[str]] = {}
        self._tf_by_id: dict[str, Counter[str]] = {}
        self._df: Counter[str] = Counter()
        self._vectors_by_id: dict[str, dict[int, float]] = {}
        self._files: dict[str, _IndexedFileRecord] = {}

    @property
    def chunk_count(self) -> int:
        with self._lock:
            return len(self._chunk_order)

    @property
    def indexed_files(self) -> list[str]:
        with self._lock:
            return sorted(self._files.keys())

    def _compute_file_hash(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _build_chunks_for_file(self, path: Path) -> list[DocumentChunk]:
        resolved = str(path.resolve())
        pages = _extract_pages_for_file(path)
        built: list[DocumentChunk] = []
        chunk_idx = 0

        for page_num, page_text in pages:
            lines = page_text.splitlines()
            if not lines:
                continue
            step = max(1, self._chunk_lines - self._overlap_lines)
            for start_zero in range(0, len(lines), step):
                end_zero = min(len(lines), start_zero + self._chunk_lines)
                slice_lines = lines[start_zero:end_zero]
                body = "\n".join(slice_lines).strip()
                if not body:
                    continue
                chunk_idx += 1
                start_line = start_zero + 1
                end_line = end_zero
                c_hash = hashlib.sha256(
                    f"{resolved}:{page_num}:{start_line}:{end_line}:{body}".encode()
                ).hexdigest()[:16]
                built.append(
                    DocumentChunk(
                        chunk_id=f"{resolved}#{chunk_idx}:{c_hash}",
                        content=body,
                        citation=ChunkCitation(
                            file_path=resolved,
                            page_number=page_num,
                            start_line=start_line,
                            end_line=end_line,
                        ),
                        content_hash=c_hash,
                    )
                )
        return built

    def _remove_file_chunks_unlocked(self, resolved_path: str, record: _IndexedFileRecord) -> None:
        for cid in record.chunk_ids:
            toks = self._tokens_by_id.pop(cid, [])
            self._tf_by_id.pop(cid, None)
            self._vectors_by_id.pop(cid, None)
            self._chunks.pop(cid, None)
            if cid in self._chunk_order:
                self._chunk_order.remove(cid)
            for uniq_tok in set(toks):
                if self._df[uniq_tok] > 1:
                    self._df[uniq_tok] -= 1
                else:
                    self._df.pop(uniq_tok, None)

    def remove_file(self, file_path: Path | str) -> bool:
        """Remove an indexed file and its chunks from the index."""
        resolved = str(Path(file_path).resolve())
        with self._lock:
            rec = self._files.pop(resolved, None)
            if rec is None:
                return False
            self._remove_file_chunks_unlocked(resolved, rec)
            return True

    def index_file(self, file_path: Path | str, *, force: bool = False) -> int:
        """Incrementally index a single file if new or modified; return active chunk count."""
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            return 0
        resolved = str(path.resolve())
        stat = path.stat()
        file_hash = self._compute_file_hash(path)

        with self._lock:
            existing = self._files.get(resolved)
            if (
                not force
                and existing is not None
                and existing.mtime_ns == stat.st_mtime_ns
                and existing.content_hash == file_hash
            ):
                return len(existing.chunk_ids)

            if existing is not None:
                self._remove_file_chunks_unlocked(resolved, existing)

            new_chunks = self._build_chunks_for_file(path)
            new_ids: list[str] = []
            for ch in new_chunks:
                toks = _tokenize(ch.content)
                tf = Counter(toks)
                self._chunks[ch.chunk_id] = ch
                self._chunk_order.append(ch.chunk_id)
                self._tokens_by_id[ch.chunk_id] = toks
                self._tf_by_id[ch.chunk_id] = tf
                self._vectors_by_id[ch.chunk_id] = _vectorize(toks)
                for uniq_tok in set(toks):
                    self._df[uniq_tok] += 1
                new_ids.append(ch.chunk_id)

            self._files[resolved] = _IndexedFileRecord(
                mtime_ns=stat.st_mtime_ns,
                content_hash=file_hash,
                chunk_ids=new_ids,
            )
            return len(new_ids)

    def index_directory(
        self,
        directory: Path | str,
        *,
        recursive: bool = True,
        prune_missing: bool = True,
    ) -> dict[str, int]:
        """Scan a directory and incrementally index added/changed files."""
        root = Path(directory)
        if not root.exists() or not root.is_dir():
            return {"indexed": 0, "skipped": 0, "removed": 0}

        iterator: Iterable[Path] = root.rglob("*") if recursive else root.glob("*")
        seen_paths: set[str] = set()
        indexed = 0
        skipped = 0

        for entry in iterator:
            if not entry.is_file():
                continue
            resolved = str(entry.resolve())
            seen_paths.add(resolved)
            stat = entry.stat()
            file_hash = self._compute_file_hash(entry)
            with self._lock:
                existing = self._files.get(resolved)
                if (
                    existing is not None
                    and existing.mtime_ns == stat.st_mtime_ns
                    and existing.content_hash == file_hash
                ):
                    skipped += 1
                    continue
            count = self.index_file(entry, force=True)
            if count > 0 or resolved in self._files:
                indexed += 1

        removed = 0
        if prune_missing:
            root_prefix = str(root.resolve())
            with self._lock:
                stale = [
                    fp
                    for fp in list(self._files.keys())
                    if fp.startswith(root_prefix) and fp not in seen_paths
                ]
                for fp in stale:
                    if self.remove_file(fp):
                        removed += 1

        return {"indexed": indexed, "skipped": skipped, "removed": removed}

    def search(self, query: str, *, top_k: int = 5) -> list[RagSearchResult]:
        """Rank chunks using a blend of BM25 lexical score and vector cosine similarity."""
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []
        q_vec = _vectorize(q_tokens)

        with self._lock:
            n_docs = len(self._chunk_order)
            if n_docs == 0:
                return []

            avg_len = (
                sum(len(self._tokens_by_id.get(cid, ())) for cid in self._chunk_order) / n_docs
            ) or 1.0
            k1 = 1.5
            b = 0.75

            raw_bm25: dict[str, float] = {}
            raw_vec: dict[str, float] = {}

            for cid in self._chunk_order:
                tf = self._tf_by_id.get(cid)
                doc_len = len(self._tokens_by_id.get(cid, ()))
                bm_val = 0.0
                if tf:
                    for tok in q_tokens:
                        freq = tf.get(tok, 0)
                        if freq <= 0:
                            continue
                        df_val = self._df.get(tok, 0)
                        idf = math.log(1.0 + (n_docs - df_val + 0.5) / (df_val + 0.5))
                        denom = freq + k1 * (1.0 - b + b * (doc_len / avg_len))
                        bm_val += idf * ((freq * (k1 + 1.0)) / max(denom, 1e-9))
                raw_bm25[cid] = bm_val
                raw_vec[cid] = _cosine_similarity(q_vec, self._vectors_by_id.get(cid, {}))

            max_bm = max(raw_bm25.values(), default=0.0)
            max_vc = max(raw_vec.values(), default=0.0)

            scored: list[RagSearchResult] = []
            for cid in self._chunk_order:
                norm_bm = (raw_bm25[cid] / max_bm) if max_bm > 0.0 else 0.0
                norm_vc = (raw_vec[cid] / max_vc) if max_vc > 0.0 else 0.0
                combined = (self._alpha * norm_vc) + ((1.0 - self._alpha) * norm_bm)
                if combined > 0.0:
                    scored.append(
                        RagSearchResult(
                            chunk=self._chunks[cid],
                            score=combined,
                            bm25_score=raw_bm25[cid],
                            vector_score=raw_vec[cid],
                        )
                    )

            scored.sort(key=lambda item: item.score, reverse=True)
            return scored[: max(1, top_k)]


class IncrementalDirectoryWatcher:
    """Background polling watcher that triggers incremental HybridLocalRagIndex updates."""

    def __init__(
        self,
        index: HybridLocalRagIndex,
        directory: Path | str,
        *,
        poll_interval_sec: float = 1.0,
        recursive: bool = True,
    ) -> None:
        self._index = index
        self._directory = Path(directory)
        self._poll_interval = max(0.05, poll_interval_sec)
        self._recursive = recursive
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def poll_once(self) -> dict[str, int]:
        """Run one incremental scan pass over the watched directory."""
        return self._index.index_directory(self._directory, recursive=self._recursive)

    def start(self) -> None:
        """Start background directory monitoring."""
        if self.is_running:
            return
        self._stop_event.clear()
        self.poll_once()

        def _loop() -> None:
            while not self._stop_event.wait(self._poll_interval):
                self.poll_once()

        self._thread = threading.Thread(target=_loop, name="aura-rag-watcher", daemon=True)
        self._thread.start()

    def stop(self, *, timeout: float = 2.0) -> None:
        """Stop background directory monitoring cleanly."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
