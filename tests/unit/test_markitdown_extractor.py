"""Unit tests for base MarkItDown integration, revocation, and fencing."""

from __future__ import annotations

import sys
import types
from pathlib import Path

from aura.knowledge.markitdown_extractor import (
    MARKITDOWN_SOURCE_ID,
    default_markitdown_manifest,
    extract_markdown_with_markitdown,
    fence_extracted_document,
)
from aura.security.external_intake import AuthorizedExternalRegistry


def test_markitdown_manifest_is_mit_and_ocr_free() -> None:
    manifest = default_markitdown_manifest()
    assert manifest.license_status.value == "MIT"
    assert manifest.package_names == ("markitdown",)
    assert "pymupdf" not in manifest.package_names


def test_markitdown_returns_none_when_revoked(tmp_path: Path, monkeypatch) -> None:
    doc = tmp_path / "notes.html"
    doc.write_text("<h1>Title</h1><p>Body</p>", encoding="utf-8")

    registry = AuthorizedExternalRegistry()
    registry.register(default_markitdown_manifest())
    registry.revoke(MARKITDOWN_SOURCE_ID, reason="Disabled")

    fake_mod = types.ModuleType("markitdown")

    class _FakeConverter:
        def __init__(self, *, enable_plugins: bool = False) -> None:
            assert enable_plugins is False

        def convert_local(self, _path: str) -> object:
            return types.SimpleNamespace(markdown="# Title\n\nBody")

    fake_mod.MarkItDown = _FakeConverter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "markitdown", fake_mod)

    assert extract_markdown_with_markitdown(doc, registry=registry) is None


def test_markitdown_extracts_and_fences_output(tmp_path: Path, monkeypatch) -> None:
    doc = tmp_path / "slides.pptx"
    doc.write_bytes(b"fake-pptx")

    fake_mod = types.ModuleType("markitdown")

    class _FakeConverter:
        def __init__(self, *, enable_plugins: bool = False) -> None:
            assert enable_plugins is False

        def convert_local(self, _path: str) -> object:
            return types.SimpleNamespace(markdown="# Deck\n\n- Point A")

    fake_mod.MarkItDown = _FakeConverter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "markitdown", fake_mod)

    res = extract_markdown_with_markitdown(doc)
    assert res is not None
    assert "Point A" in res.markdown
    fenced = fence_extracted_document(res)
    assert fenced.startswith('<untrusted_observation source="markitdown_base"')
