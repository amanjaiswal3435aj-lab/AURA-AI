"""Structured Markdown, DOCX, and PDF exporters for DeepResearchReport artifacts."""

from __future__ import annotations

import hashlib
import textwrap
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from docx import Document
from pydantic import BaseModel, ConfigDict, Field

from aura.browser.contracts import BrowserSecurityError
from aura.browser.deep_research import DeepResearchReport

ExportFormat = Literal["markdown", "md", "docx", "pdf"]

_ASCII_TRANSLATION = str.maketrans(
    {
        "\u2014": "--",
        "\u2013": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2022": "*",
        "\u2026": "...",
        "\u00a0": " ",
    }
)


class ReportExportResult(BaseModel):
    """Immutable receipt returned after exporting a DeepResearchReport."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format: Literal["markdown", "docx", "pdf"]
    output_path: str
    size_bytes: int = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64)
    citation_count: int = Field(ge=0)


def _validate_export_path(
    output_path: str | Path,
    *,
    allowed_roots: Sequence[str | Path],
) -> Path:
    """Resolve output_path and enforce containment inside approved directories."""
    if not allowed_roots:
        raise BrowserSecurityError(
            "Report export denied because no approved output directories are configured."
        )
    candidate = Path(output_path).expanduser().resolve()
    approved = [Path(root).expanduser().resolve() for root in allowed_roots]
    if not any(candidate.is_relative_to(root) for root in approved):
        raise BrowserSecurityError(
            f"Export path '{candidate}' is outside configured approved directories."
        )
    candidate.parent.mkdir(parents=True, exist_ok=True)
    return candidate


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def render_report_markdown(report: DeepResearchReport) -> str:
    """Render a DeepResearchReport into cited Markdown with a verification table."""
    lines: list[str] = [
        f"# Deep Research Report: {report.topic}",
        "",
        f"- **Generated (UTC):** {report.generated_at.isoformat()}",
        f"- **Queries Executed:** {', '.join(report.queries_executed) or 'None'}",
        f"- **Sources Checked:** {report.verification.checked_sources}",
        f"- **Verified Citations:** {report.verification.valid_citations}",
        "- **Verification Status:** "
        f"{'VERIFIED' if report.verification.verified else 'NEEDS REVIEW'}",
        "",
        "## Executive Summary",
        "",
        report.executive_summary,
        "",
    ]

    if report.key_findings:
        lines.extend(["## Key Findings", ""])
        for finding in report.key_findings:
            lines.append(f"- {finding}")
        lines.append("")

    if report.verified_claims:
        lines.extend(
            [
                "## Cross-Source Claim Verification",
                "",
                "| ID | Status | Confidence | Supporting | Conflicting | Claim | Rationale |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for claim in report.verified_claims:
            safe_stmt = claim.statement.replace("|", "\\|")
            safe_rat = claim.rationale.replace("|", "\\|")
            supp = " ".join(claim.supporting_citations) or "—"
            conf = " ".join(claim.conflicting_citations) or "—"
            lines.append(
                f"| {claim.claim_id} | {claim.status.value.upper()} | "
                f"{claim.confidence:.2f} | {supp} | {conf} | {safe_stmt} | {safe_rat} |"
            )
        lines.append("")

    lines.extend(["## Cited Sources", ""])
    if not report.sources:
        lines.append("No sources were verified.")
    else:
        for src in report.sources:
            cit = src.citation
            lines.append(f"### {cit.citation_id} {cit.title}")
            lines.append(f"- **URL:** {cit.url}")
            lines.append(f"- **Domain:** {cit.domain}")
            lines.append(f"- **Retrieved (UTC):** {cit.retrieved_at.isoformat()}")
            lines.append(f"- **Content Digest (SHA-256):** `{cit.content_digest[:16]}...`")
            if src.injection_warnings:
                lines.append(f"- **Sanitization Warnings:** {', '.join(src.injection_warnings)}")
            if src.summary:
                lines.append("")
                lines.append(src.summary)
            lines.append("")

    if report.skipped_urls:
        lines.extend(["## Skipped / Blocked Candidates", ""])
        for skipped in report.skipped_urls:
            lines.append(f"- {skipped}")
        lines.append("")

    lines.extend(["> **Security Notice:** " + report.untrusted_notice, ""])
    return "\n".join(lines)


def _export_markdown(report: DeepResearchReport, destination: Path) -> ReportExportResult:
    content = render_report_markdown(report)
    destination.write_text(content, encoding="utf-8", newline="\n")
    return ReportExportResult(
        format="markdown",
        output_path=str(destination),
        size_bytes=destination.stat().st_size,
        sha256=_file_sha256(destination),
        citation_count=len(report.citations),
    )


def _export_docx(report: DeepResearchReport, destination: Path) -> ReportExportResult:
    doc = Document()
    doc.add_heading(f"Deep Research Report: {report.topic}", level=1)
    doc.add_paragraph(
        f"Generated (UTC): {report.generated_at.isoformat()} | "
        f"Verified Sources: {report.verification.valid_citations} | "
        f"Status: {'VERIFIED' if report.verification.verified else 'NEEDS REVIEW'}"
    )

    doc.add_heading("Executive Summary", level=2)
    doc.add_paragraph(report.executive_summary)

    if report.key_findings:
        doc.add_heading("Key Findings", level=2)
        for finding in report.key_findings:
            doc.add_paragraph(finding, style="List Bullet")

    if report.verified_claims:
        doc.add_heading("Cross-Source Claim Verification", level=2)
        table = doc.add_table(rows=1, cols=5)
        headers = ("ID", "Status", "Confidence", "Citations", "Claim & Rationale")
        for idx, text in enumerate(headers):
            table.rows[0].cells[idx].text = text
        for claim in report.verified_claims:
            row = table.add_row().cells
            row[0].text = claim.claim_id
            row[1].text = claim.status.value.upper()
            row[2].text = f"{claim.confidence:.2f}"
            cite_parts = list(claim.supporting_citations)
            if claim.conflicting_citations:
                cite_parts.append("vs " + " ".join(claim.conflicting_citations))
            row[3].text = " ".join(cite_parts)
            row[4].text = f"{claim.statement} ({claim.rationale})"

    doc.add_heading("Cited Sources", level=2)
    for src in report.sources:
        cit = src.citation
        doc.add_heading(f"{cit.citation_id} {cit.title}", level=3)
        doc.add_paragraph(f"URL: {cit.url} ({cit.domain})")
        doc.add_paragraph(f"Digest: {cit.content_digest[:16]}... | Query: {src.query_origin}")
        if src.summary:
            doc.add_paragraph(src.summary)

    doc.add_paragraph(f"Security Notice: {report.untrusted_notice}")
    doc.save(str(destination))
    return ReportExportResult(
        format="docx",
        output_path=str(destination),
        size_bytes=destination.stat().st_size,
        sha256=_file_sha256(destination),
        citation_count=len(report.citations),
    )


def _pdf_escape(text: str) -> str:
    safe = text.translate(_ASCII_TRANSLATION).encode("latin-1", errors="replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_pdf_bytes(lines: Sequence[tuple[str, bool]]) -> bytes:
    """Build a valid multi-page PDF 1.4 document using standard Helvetica Type1 fonts."""
    page_height = 792
    margin_top = 56
    margin_bottom = 54
    margin_left = 48
    line_height_body = 14
    line_height_heading = 18

    pages: list[list[tuple[int, str, bool]]] = []
    current_page: list[tuple[int, str, bool]] = []
    y = page_height - margin_top

    for raw_text, is_heading in lines:
        step = line_height_heading if is_heading else line_height_body
        wrap_width = 72 if is_heading else 92
        wrapped = textwrap.wrap(raw_text, width=wrap_width) if raw_text.strip() else [""]
        for segment in wrapped:
            if y - step < margin_bottom:
                pages.append(current_page)
                current_page = []
                y = page_height - margin_top
            current_page.append((y, segment, is_heading))
            y -= step

    if current_page or not pages:
        pages.append(current_page)

    objects: dict[int, bytes] = {}
    objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    objects[4] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"

    page_obj_ids: list[int] = []
    next_id = 5
    for page_lines in pages:
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        page_obj_ids.append(page_id)

        stream_cmds = ["BT"]
        for y_pos, text_line, is_heading in page_lines:
            if not text_line:
                continue
            font_ref = "/F2 12 Tf" if is_heading else "/F1 9.5 Tf"
            stream_cmds.append(font_ref)
            stream_cmds.append(f"1 0 0 1 {margin_left} {y_pos} Tm")
            stream_cmds.append(f"({_pdf_escape(text_line)}) Tj")
        stream_cmds.append("ET")
        stream_bytes = ("\n".join(stream_cmds) + "\n").encode("latin-1", errors="replace")

        objects[content_id] = (
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream"
        )
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 {page_height}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")

    kids_str = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
    objects[2] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_obj_ids)} >>".encode("ascii")
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"

    max_obj_id = max(objects)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    for obj_id in range(1, max_obj_id + 1):
        offsets[obj_id] = len(out)
        out.extend(f"{obj_id} 0 obj\n".encode("ascii"))
        out.extend(objects[obj_id])
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {max_obj_id + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for obj_id in range(1, max_obj_id + 1):
        out.extend(f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii"))

    out.extend(
        (
            f"trailer\n<< /Size {max_obj_id + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


def _export_pdf(report: DeepResearchReport, destination: Path) -> ReportExportResult:
    pdf_lines: list[tuple[str, bool]] = [
        (f"Deep Research Report: {report.topic}", True),
        (
            f"Generated (UTC): {report.generated_at.isoformat()} | "
            f"Verified Citations: {report.verification.valid_citations}",
            False,
        ),
        ("", False),
        ("Executive Summary", True),
        (report.executive_summary, False),
        ("", False),
    ]

    if report.key_findings:
        pdf_lines.append(("Key Findings", True))
        for finding in report.key_findings:
            pdf_lines.append((f"- {finding}", False))
        pdf_lines.append(("", False))

    if report.verified_claims:
        pdf_lines.append(("Cross-Source Claim Verification", True))
        for claim in report.verified_claims:
            cites = " ".join(claim.supporting_citations + claim.conflicting_citations)
            pdf_lines.append(
                (
                    f"{claim.claim_id} [{claim.status.value.upper()} {claim.confidence:.2f}] "
                    f"{claim.statement} {cites}",
                    False,
                )
            )
            pdf_lines.append((f"  Rationale: {claim.rationale}", False))
        pdf_lines.append(("", False))

    pdf_lines.append(("Cited Sources", True))
    for src in report.sources:
        cit = src.citation
        pdf_lines.append((f"{cit.citation_id} {cit.title} -- {cit.url}", False))
        pdf_lines.append((f"  Domain: {cit.domain} | Digest: {cit.content_digest[:16]}...", False))
        if src.summary:
            for line in src.summary.splitlines():
                pdf_lines.append((f"  {line}", False))
    pdf_lines.append(("", False))
    pdf_lines.append((f"Security Notice: {report.untrusted_notice}", False))

    destination.write_bytes(_build_pdf_bytes(pdf_lines))
    return ReportExportResult(
        format="pdf",
        output_path=str(destination),
        size_bytes=destination.stat().st_size,
        sha256=_file_sha256(destination),
        citation_count=len(report.citations),
    )


def export_research_report(
    report: DeepResearchReport,
    output_path: str | Path,
    export_format: ExportFormat | None = None,
    *,
    allowed_roots: Sequence[str | Path],
) -> ReportExportResult:
    """Export a DeepResearchReport to Markdown, DOCX, or PDF inside approved directories."""
    destination = _validate_export_path(output_path, allowed_roots=allowed_roots)
    inferred = (export_format or destination.suffix.lstrip(".") or "markdown").strip().lower()
    if inferred in {"md", "markdown"}:
        return _export_markdown(report, destination)
    if inferred == "docx":
        return _export_docx(report, destination)
    if inferred == "pdf":
        return _export_pdf(report, destination)
    raise ValueError(f"Unsupported report export format: '{inferred}'. Use markdown, docx, or pdf.")
