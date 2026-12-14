"""Unit tests for document_ops: PDF ops, archive creation, format conversion, Recycle Bin."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.document_ops import create_document_ops_tools, parse_page_spec
from aura.tools.exceptions import ToolExecutionError


class FakeDocumentBackend:
    def __init__(self) -> None:
        self.docx_pdf_calls: list[tuple[Path, Path]] = []
        self.image_calls: list[tuple[Path, Path, str]] = []
        self.emptied_count = 0

    def convert_docx_to_pdf(self, source: Path, output: Path) -> None:
        self.docx_pdf_calls.append((source, output))
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        with output.open("wb") as fh:
            writer.write(fh)

    def convert_image_format(self, source: Path, output: Path, target_ext: str) -> None:
        self.image_calls.append((source, output, target_ext))
        output.write_bytes(b"FAKEIMG")

    def empty_recycle_bin(self) -> None:
        self.emptied_count += 1


def _make_blank_pdf(path: Path, pages: int) -> None:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    with path.open("wb") as fh:
        writer.write(fh)


def test_parse_page_spec_ranges_and_order() -> None:
    assert parse_page_spec("3,1-2,5", 5) == (2, 0, 1, 4)
    assert parse_page_spec("4-2", 5) == (3, 2, 1)
    with pytest.raises(ToolExecutionError, match="out of bounds"):
        parse_page_spec("1-6", 5)


@pytest.mark.asyncio
async def test_pdf_merge_transform_and_extract(tmp_path: Path) -> None:
    pdf_a = tmp_path / "a.pdf"
    pdf_b = tmp_path / "b.pdf"
    _make_blank_pdf(pdf_a, 2)
    _make_blank_pdf(pdf_b, 3)

    tools = {
        t.metadata.name: t
        for t in create_document_ops_tools(
            approved_directories=(tmp_path,),
            backend=FakeDocumentBackend(),
        )
    }
    assert len(tools) == 6

    merged = tmp_path / "merged.pdf"
    m_out = await tools["merge_pdfs"].execute(
        tools["merge_pdfs"].input_model(
            input_paths=(str(pdf_a), str(pdf_b)),
            output_path=str(merged),
        )
    )
    assert m_out.total_pages == 5 and merged.exists()

    # Extract & reorder pages 5, 1-2 with stream compression
    reordered = tmp_path / "reordered.pdf"
    t_out = await tools["transform_pdf_pages"].execute(
        tools["transform_pdf_pages"].input_model(
            pdf_path=str(merged),
            operation="extract_or_reorder",
            pages="5,1-2",
            output_path=str(reordered),
            compress_streams=True,
        )
    )
    assert t_out.source_pages == 5
    assert len(PdfReader(str(reordered)).pages) == 3

    # Split into individual pages
    split_dir = tmp_path / "split_out"
    s_out = await tools["transform_pdf_pages"].execute(
        tools["transform_pdf_pages"].input_model(
            pdf_path=str(reordered),
            operation="split_each_page",
            destination_path=str(split_dir),
        )
    )
    assert len(s_out.output_files) == 3

    # Extract text/metadata
    txt_out = await tools["extract_pdf_text"].execute(
        tools["extract_pdf_text"].input_model(pdf_path=str(merged), pages="1-2")
    )
    assert txt_out.total_pages == 5 and txt_out.extracted_pages == (1, 2)


@pytest.mark.asyncio
async def test_create_archive_conversions_recycle_bin_and_policy(tmp_path: Path) -> None:
    backend = FakeDocumentBackend()
    tools = {
        t.metadata.name: t
        for t in create_document_ops_tools(
            approved_directories=(tmp_path,),
            backend=backend,
        )
    }

    # Safe project zip excluding .env and .git
    proj = tmp_path / "demo_proj"
    proj.mkdir()
    (proj / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (proj / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (proj / ".git").mkdir()
    (proj / ".git" / "config").write_text("x", encoding="utf-8")

    zip_path = tmp_path / "demo.zip"
    arc_out = await tools["create_archive"].execute(
        tools["create_archive"].input_model(
            source_path=str(proj),
            archive_path=str(zip_path),
            exclude_sensitive=True,
        )
    )
    assert arc_out.files_archived == 1 and arc_out.skipped_count >= 2
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert zf.namelist() == ["main.py"]

    # TXT -> DOCX -> TXT roundtrip + DOCX -> PDF via backend
    note_txt = tmp_path / "note.txt"
    note_txt.write_text("Hello AURA\nLine 2", encoding="utf-8")
    note_docx = tmp_path / "note.docx"
    note_back = tmp_path / "note_back.txt"
    note_pdf = tmp_path / "note.pdf"

    await tools["convert_file_format"].execute(
        tools["convert_file_format"].input_model(
            source_path=str(note_txt), output_path=str(note_docx)
        )
    )
    await tools["convert_file_format"].execute(
        tools["convert_file_format"].input_model(
            source_path=str(note_docx), output_path=str(note_back)
        )
    )
    assert "Hello AURA" in note_back.read_text(encoding="utf-8")

    await tools["convert_file_format"].execute(
        tools["convert_file_format"].input_model(
            source_path=str(note_docx), output_path=str(note_pdf)
        )
    )
    assert note_pdf.exists() and len(backend.docx_pdf_calls) == 1

    # CSV -> XLSX -> JSON roundtrip
    src_csv = tmp_path / "data.csv"
    src_csv.write_text("name,score\nAman,98\n", encoding="utf-8")
    mid_xlsx = tmp_path / "data.xlsx"
    out_json = tmp_path / "data.json"
    await tools["convert_file_format"].execute(
        tools["convert_file_format"].input_model(
            source_path=str(src_csv), output_path=str(mid_xlsx)
        )
    )
    await tools["convert_file_format"].execute(
        tools["convert_file_format"].input_model(
            source_path=str(mid_xlsx), output_path=str(out_json)
        )
    )
    assert '"Aman"' in out_json.read_text(encoding="utf-8")

    # Empty Recycle Bin tool
    rb_out = await tools["empty_recycle_bin"].execute(tools["empty_recycle_bin"].input_model())
    assert rb_out.emptied is True and backend.emptied_count == 1

    # Policy tiers: READ_ONLY allow, LOCAL_WRITE approval, DESTRUCTIVE deny, unapproved path deny
    strict = PolicyEngine(
        PolicyConfig(
            approved_directories=(tmp_path,),
            allow_destructive_with_approval=False,
        )
    )
    assert (
        strict.evaluate(tools["extract_pdf_text"].metadata, {"pdf_path": str(note_pdf)}).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        strict.evaluate(
            tools["merge_pdfs"].metadata,
            {"input_paths": [str(note_pdf), str(note_pdf)], "output_path": str(tmp_path / "o.pdf")},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        strict.evaluate(
            tools["merge_pdfs"].metadata,
            {
                "input_paths": [str(tmp_path.parent / "outside.pdf"), str(note_pdf)],
                "output_path": str(tmp_path / "o.pdf"),
            },
        ).decision
        is PolicyDecisionKind.DENY
    )
    assert (
        strict.evaluate(tools["empty_recycle_bin"].metadata, {}).decision is PolicyDecisionKind.DENY
    )
