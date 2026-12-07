# Phase 9A -- Personal Knowledge Management (PKM)

## Overview

Phase 9A adds local-first Personal Knowledge Management (`aura.knowledge`) so AURA can discover, extract, chunk, embed, search, summarize, compare, and answer questions grounded in personal documents inside user-approved directories.

Every indexed chunk preserves structured location metadata (`page_number`, `sheet_name`, `section_heading`, `symbol_name`, `line_start`-`line_end`, `row_start`-`row_end`, `table_index`, or `image_dimensions`) so every RAG answer, summary, or comparison identifies the supporting source files and exact locations.

## Architecture

- **`src/aura/knowledge/contracts.py`** -- Immutable Pydantic contracts (`KnowledgeConfig`, `ChunkLocator`, `DocumentMetadata`, `DocumentChunk`, `SearchHit`, `KnowledgeCitation`, `GroundedAnswer`, `DocumentSummary`, `DocumentComparison`, `IndexReport`, `IndexStats`).
- **`src/aura/knowledge/untrusted.py`** -- Control/bidi stripping, prompt-injection signal detection, and `<UNTRUSTED_DOCUMENT_DATA>` fencing.
- **`src/aura/knowledge/discovery.py`** -- Approved-root discovery backed by `aura.tools.path_security` (blocks traversal, junctions/symlinks, ADS, reserved names, oversized files, and secret files like `.env`, `.pem`, `.key`, `credentials.json`).
- **`src/aura/knowledge/extractors.py`** -- Format-aware extractors for `.pdf` (`pypdf`), `.docx` (`python-docx`), `.xlsx` (`openpyxl`), `.csv`, `.json`, `.md`, `.txt`, `.py` (AST symbol-aware), source code, and images (metadata + optional local Ollama vision adapter).
- **`src/aura/knowledge/chunker.py`** -- Bounded overlapping chunker preserving exact section/page/sheet/line locators.
- **`src/aura/knowledge/embeddings.py`** -- Local loopback Ollama `/api/embed` provider with deterministic pure-Python feature-hashed fallback.
- **`src/aura/knowledge/store.py` & `0003_knowledge_index.py`** -- Atomic SQLite WAL + FTS5 BM25 + serialized vector store managed via Alembic migration `0003_knowledge_index`.
- **`src/aura/knowledge/retrieval.py`** -- Keyword (FTS5 BM25), semantic (cosine), and hybrid Reciprocal Rank Fusion (RRF) search.
- **`src/aura/knowledge/rag.py`** -- Grounded Q&A, single-document summarization, and multi-document comparison with `<UNTRUSTED_DOCUMENT_DATA>` fencing, cloud privacy guard, and deterministic extractive fallback.
- **`src/aura/knowledge/service.py`** -- Lifecycle-managed `KnowledgeService` registered in `Application` (17 services total).
- **`src/aura/tools/knowledge_management.py`** -- 9 controlled `ToolCategory.KNOWLEDGE` tools (51 built-in tools total).

## Registered Knowledge Tools (9)

| Tool | Risk Tier | Default Policy | Purpose |
| :--- | :--- | :--- | :--- |
| `knowledge_status` | `read_only` | Auto-approved | Index counts, tracked roots, formats, last refresh |
| `knowledge_list_documents` | `read_only` | Auto-approved | List indexed documents with metadata and chunk counts |
| `knowledge_search` | `read_only` | Auto-approved | Keyword, semantic, or hybrid RRF search with citations |
| `knowledge_ask` | `read_only` | Auto-approved | Grounded RAG Q&A with verified file + location citations |
| `knowledge_summarize_document` | `read_only` | Auto-approved | Section/page-cited summary of an indexed document |
| `knowledge_compare_documents` | `read_only` | Auto-approved | Compare 2-5 indexed documents with per-claim citations |
| `knowledge_index_directory` | `local_write` | Require approval | Index supported files inside an approved directory |
| `knowledge_refresh_index` | `local_write` | Require approval | Incremental refresh + prune deleted files from index |
| `knowledge_delete_document` | `local_write` | Require approval | Remove one document from SQLite index (source file untouched) |

## Configuration (`AURA_KNOWLEDGE_*`)

```powershell
$env:AURA_AGENT_APPROVED_DIRECTORIES = "D:\Notes;D:\StudyDocs"
$env:AURA_KNOWLEDGE_MAX_FILE_BYTES = "20971520"
$env:AURA_KNOWLEDGE_MAX_FILES_PER_INDEX = "500"
$env:AURA_KNOWLEDGE_CHUNK_MAX_CHARS = "1200"
$env:AURA_KNOWLEDGE_CHUNK_OVERLAP_CHARS = "180"
$env:AURA_KNOWLEDGE_EMBEDDING_DIMENSIONS = "256"
# Optional local Ollama embedding / vision models:
# $env:AURA_KNOWLEDGE_EMBEDDING_MODEL = "nomic-embed-text"
# $env:AURA_KNOWLEDGE_ENABLE_IMAGE_VISION = "true"
# $env:AURA_KNOWLEDGE_VISION_MODEL = "llava"
```
