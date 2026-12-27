"""Unit tests for base MarkItDown integration, revocation, fixtures, and fencing."""

from __future__ import annotations

import io
import socket
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest

from aura.knowledge.markitdown_extractor import (
    MARKITDOWN_SOURCE_ID,
    default_markitdown_manifest,
    extract_markdown_with_markitdown,
    fence_extracted_document,
)
from aura.security.external_intake import AuthorizedExternalRegistry

pytestmark = pytest.mark.governance

DISALLOWED_OCR_OR_AGPL_MODULES = frozenset(
    {"fitz", "pymupdf", "pytesseract", "easyocr", "paddleocr"}
)


def test_markitdown_extractor_cold_import_has_no_cycle() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "from aura.knowledge import markitdown_extractor"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_markitdown_manifest_is_mit_and_ocr_free() -> None:
    manifest = default_markitdown_manifest()
    assert manifest.license_status.value == "MIT"
    assert manifest.package_names == ("markitdown",)
    assert "pymupdf" not in manifest.package_names


def test_markitdown_returns_none_when_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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


def test_markitdown_extracts_and_fences_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = tmp_path / "slides.pptx"
    with zipfile.ZipFile(doc, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")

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


def test_real_markitdown_extracts_html_offline_without_ocr_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _block_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Local HTML extraction must not open network sockets.")

    monkeypatch.setattr(socket, "create_connection", _block_network)

    registry = AuthorizedExternalRegistry()
    registry.register(default_markitdown_manifest())

    html_doc = tmp_path / "policy.html"
    html_doc.write_text(
        "<!doctype html><html><body>"
        "<h1>Governance Policy</h1>"
        "<p>Vault secrets stay isolated.</p>"
        "<ul><li>MIT dependencies</li><li>No AGPL</li></ul>"
        "</body></html>",
        encoding="utf-8",
    )

    res = extract_markdown_with_markitdown(html_doc, registry=registry)
    assert res is not None
    assert res.converter_used == MARKITDOWN_SOURCE_ID
    assert res.truncated is False
    assert "Governance Policy" in res.markdown
    assert "Vault secrets stay isolated." in res.markdown
    assert "<h1>" not in res.markdown
    assert not (DISALLOWED_OCR_OR_AGPL_MODULES & set(sys.modules))

    fenced = fence_extracted_document(res)
    assert fenced.startswith('<untrusted_observation source="markitdown_base"')
    assert "file=policy.html" in fenced


def test_real_markitdown_truncates_large_html_output(tmp_path: Path) -> None:
    html_doc = tmp_path / "long_note.html"
    body = "alpha beta gamma " * 20
    html_doc.write_text(
        f"<html><body><h1>Heading</h1><p>{body}</p></body></html>",
        encoding="utf-8",
    )

    res = extract_markdown_with_markitdown(html_doc, max_chars=40)
    assert res is not None
    assert res.truncated is True
    assert res.markdown.endswith("...[truncated]")


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("already_markdown.md", b"# Native Markdown\n\nHandled outside MarkItDown."),
        ("blocked_pdf.pdf", b"%PDF-1.4\n%excluded-from-markitdown"),
        ("unsupported.bin", b"\x00\x01\x02\x03binary"),
        ("empty.html", b""),
        ("whitespace.html", b"   \n\t  "),
        ("spoofed_text.docx", b"not-a-valid-zip-archive"),
        ("spoofed_html.xlsx", b"<html><body>spoofed</body></html>"),
        ("spoofed_text.epub", b"plain text pretending to be epub"),
        ("corrupt.docx", b"PK\x03\x04\x14\x00\x00\x00\x08\x00\xff\xfe\x00\x00\x89PNG"),
    ],
)
def test_markitdown_returns_none_for_unsupported_empty_and_malformed_inputs(
    tmp_path: Path,
    filename: str,
    payload: bytes,
) -> None:
    doc = tmp_path / filename
    doc.write_bytes(payload)

    assert extract_markdown_with_markitdown(doc) is None


def test_markitdown_rejects_polyglot_zip_with_prepended_text(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")

    doc = tmp_path / "polyglot.docx"
    doc.write_bytes(b"<html>polyglot-prefix</html>" + buf.getvalue())

    assert extract_markdown_with_markitdown(doc) is None


def test_markitdown_returns_none_for_missing_file(tmp_path: Path) -> None:
    assert extract_markdown_with_markitdown(tmp_path / "missing.html") is None
