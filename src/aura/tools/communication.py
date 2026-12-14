"""Section 8 communication, safety scanning & template tools (Items 77, 79, 80)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import urllib.parse
import uuid
import zipfile
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import resolve_approved_path

_HIGH_RISK_EXTENSIONS = frozenset(
    {
        ".exe",
        ".scr",
        ".bat",
        ".cmd",
        ".com",
        ".pif",
        ".ps1",
        ".psm1",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".hta",
        ".msi",
        ".msp",
        ".dll",
        ".cpl",
        ".lnk",
        ".iso",
        ".img",
        ".vhd",
        ".vhdx",
        ".reg",
        ".jar",
    }
)

_MACRO_EXTENSIONS = frozenset({".docm", ".xlsm", ".pptm", ".dotm", ".xltm", ".potm"})

_SUSPICIOUS_TLDS = frozenset(
    {".zip", ".mov", ".tk", ".ml", ".ga", ".cf", ".gq", ".top", ".xyz", ".click", ".work"}
)

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _slugify(value: str, fallback: str = "template") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value.strip().lower())
    return cleaned.strip("_") or fallback


def _inspect_filename_risks(filename: str) -> list[str]:
    findings: list[str] = []
    p = Path(filename)
    suffixes = [s.lower() for s in p.suffixes]
    if not suffixes:
        return findings

    last_ext = suffixes[-1]
    if last_ext in _HIGH_RISK_EXTENSIONS:
        findings.append(f"High-risk executable/script extension '{last_ext}' in '{p.name}'.")
    elif last_ext in _MACRO_EXTENSIONS:
        findings.append(f"Macro-enabled Office extension '{last_ext}' in '{p.name}'.")

    if len(suffixes) >= 2 and last_ext in (_HIGH_RISK_EXTENSIONS | _MACRO_EXTENSIONS):
        findings.append(
            f"Double file extension '{''.join(suffixes[-2:])}' disguises executable '{p.name}'."
        )
    return findings


def _inspect_url_risks(raw_url: str) -> list[str]:
    findings: list[str] = []
    cleaned = raw_url.strip()
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return [f"Malformed URL '{cleaned}'."]

    scheme = parsed.scheme.lower()
    if scheme == "http":
        findings.append(f"Unencrypted HTTP link '{cleaned}'.")
    elif scheme not in {"https"}:
        findings.append(f"Unsupported URL scheme '{scheme}:' in '{cleaned}'.")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        findings.append(f"URL '{cleaned}' contains '@' userinfo which can mask the real host.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        findings.append(f"URL '{cleaned}' has no valid hostname.")
        return findings

    if "xn--" in host:
        findings.append(f"Punycode/IDN domain '{host}' may be a homograph lookalike.")

    try:
        ipaddress.ip_address(host.strip("[]"))
        findings.append(f"Direct IP-address host '{host}' instead of a named domain.")
    except ValueError:
        logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

    for tld in _SUSPICIOUS_TLDS:
        if host.endswith(tld):
            findings.append(f"High-abuse top-level domain '{tld}' on '{host}'.")
            break

    return findings


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class ScanAttachmentAndLinksInput(StrictToolModel):
    """Scan local email attachments and URLs/text for malware & phishing cues (Item 77)."""

    file_path: str | None = Field(default=None, min_length=1, max_length=600)
    urls: tuple[str, ...] = ()
    message_text: str | None = Field(default=None, min_length=1, max_length=50000)


class ScanAttachmentAndLinksOutput(StrictToolModel):
    risk_verdict: Literal["safe", "suspicious", "high_risk"]
    safe_to_open: bool
    scanned_file: str | None = None
    urls_scanned: int = Field(ge=0)
    findings: tuple[str, ...] = ()
    detail: str


class ManageMessageTemplatesInput(StrictToolModel):
    """Save, list, fill, or delete reusable outreach/support message templates (Item 79)."""

    action: Literal["save_template", "list_templates", "render_template", "delete_template"]
    template_name: str | None = Field(default=None, min_length=1, max_length=80)
    subject_template: str = Field(default="", max_length=300)
    body_template: str | None = Field(default=None, min_length=1, max_length=12000)
    variables: dict[str, str] = Field(default_factory=dict)


class MessageTemplateRecord(StrictToolModel):
    template_name: str
    subject_template: str
    body_template: str
    required_variables: tuple[str, ...] = ()
    updated_at_utc: str


class ManageMessageTemplatesOutput(StrictToolModel):
    action: str
    templates: tuple[MessageTemplateRecord, ...] = ()
    rendered_subject: str | None = None
    rendered_body: str | None = None
    detail: str


class ManageLiveCallSessionInput(StrictToolModel):
    """Consent-locked gate for joining or recording/transcribing live calls (Item 80)."""

    action: Literal["join_call", "start_live_transcription", "stop_session", "status"]
    meeting_title: str = Field(default="Live Meeting", min_length=1, max_length=140)
    meeting_url: str | None = Field(default=None, min_length=8, max_length=600)
    participants: tuple[str, ...] = ()
    participant_consent_confirmed: bool = False


class ManageLiveCallSessionOutput(StrictToolModel):
    action: str
    active: bool
    session_id: str | None = None
    meeting_title: str
    participant_consent_confirmed: bool
    audit_log_path: str
    detail: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class ScanAttachmentAndLinksTool(
    BaseTool[ScanAttachmentAndLinksInput, ScanAttachmentAndLinksOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="scan_attachment_and_links_safety",
            description=(
                "Scan a downloaded attachment (including ZIP inner entries) and URLs/message "
                "text for dangerous file extensions, double extensions, and phishing indicators."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ScanAttachmentAndLinksInput]:
        return ScanAttachmentAndLinksInput

    @property
    def output_model(self) -> type[ScanAttachmentAndLinksOutput]:
        return ScanAttachmentAndLinksOutput

    def _run_sync(self, params: ScanAttachmentAndLinksInput) -> ScanAttachmentAndLinksOutput:
        if not params.file_path and not params.urls and not params.message_text:
            raise ToolExecutionError("Provide 'file_path', 'urls', or 'message_text' to scan.")

        findings: list[str] = []
        scanned_file_str: str | None = None

        if params.file_path:
            target = resolve_approved_path(
                params.file_path,
                self._approved_dirs,
                must_exist=True,
            )
            if not target.is_file():
                raise ToolExecutionError(f"file_path '{target}' is not a file.")
            scanned_file_str = str(target)
            findings.extend(_inspect_filename_risks(target.name))

            if zipfile.is_zipfile(target):
                try:
                    with zipfile.ZipFile(target, "r") as zf:
                        for member in zf.namelist()[:200]:
                            if member.endswith("/"):
                                continue
                            for inner_flag in _inspect_filename_risks(Path(member).name):
                                findings.append(f"Inside archive '{target.name}': {inner_flag}")
                except zipfile.BadZipFile:
                    findings.append(f"Corrupted or malformed ZIP archive '{target.name}'.")

        all_urls: list[str] = [u.strip() for u in params.urls if u.strip()]
        if params.message_text:
            for found_url in _URL_IN_TEXT_RE.findall(params.message_text):
                cleaned_u = found_url.rstrip(".,;:!?")
                if cleaned_u not in all_urls:
                    all_urls.append(cleaned_u)

        for url in all_urls:
            findings.extend(_inspect_url_risks(url))

        high_risk_markers = ("High-risk executable", "Double file extension", "Punycode/IDN")
        if any(any(m in f for m in high_risk_markers) for f in findings):
            verdict: Literal["safe", "suspicious", "high_risk"] = "high_risk"
        elif findings:
            verdict = "suspicious"
        else:
            verdict = "safe"

        safe_to_open = verdict == "safe"
        detail = (
            "No suspicious extensions or phishing indicators detected."
            if safe_to_open
            else f"Detected {len(findings)} security warning(s) (verdict={verdict})."
        )
        return ScanAttachmentAndLinksOutput(
            risk_verdict=verdict,
            safe_to_open=safe_to_open,
            scanned_file=scanned_file_str,
            urls_scanned=len(all_urls),
            findings=tuple(findings),
            detail=detail,
        )

    async def execute(
        self,
        params: ScanAttachmentAndLinksInput,
    ) -> ScanAttachmentAndLinksOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageMessageTemplatesTool(
    BaseTool[ManageMessageTemplatesInput, ManageMessageTemplatesOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._store_path = data_dir / "communication" / "message_templates.json"
        self._metadata = ToolMetadata(
            name="manage_message_templates",
            description=(
                "Store, list, fill, or delete reusable message templates with {variable} "
                "placeholders for outreach, bug reports, or support replies."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageMessageTemplatesInput]:
        return ManageMessageTemplatesInput

    @property
    def output_model(self) -> type[ManageMessageTemplatesOutput]:
        return ManageMessageTemplatesOutput

    def _load(self) -> dict[str, MessageTemplateRecord]:
        if not self._store_path.exists():
            return {}
        raw = json.loads(self._store_path.read_text(encoding="utf-8"))
        out: dict[str, MessageTemplateRecord] = {}
        for k, v in raw.get("templates", {}).items():
            out[k] = MessageTemplateRecord.model_validate(v)
        return out

    def _save(self, templates: dict[str, MessageTemplateRecord]) -> None:
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"templates": {k: v.model_dump() for k, v in sorted(templates.items())}}
        self._store_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @staticmethod
    def _extract_vars(subject: str, body: str) -> tuple[str, ...]:
        seen: list[str] = []
        for match in _PLACEHOLDER_RE.findall(f"{subject}\n{body}"):
            if match not in seen:
                seen.append(match)
        return tuple(seen)

    def _run_sync(self, params: ManageMessageTemplatesInput) -> ManageMessageTemplatesOutput:
        templates = self._load()

        if params.action == "list_templates":
            ordered = tuple(templates[k] for k in sorted(templates))
            return ManageMessageTemplatesOutput(
                action="list_templates",
                templates=ordered,
                detail=f"Loaded {len(ordered)} message template(s).",
            )

        if not params.template_name:
            raise ToolExecutionError("'template_name' is required.")
        key = _slugify(params.template_name)

        if params.action == "save_template":
            if not params.body_template:
                raise ToolExecutionError("'body_template' is required for action='save_template'.")
            req_vars = self._extract_vars(params.subject_template, params.body_template)
            rec = MessageTemplateRecord(
                template_name=key,
                subject_template=params.subject_template.strip(),
                body_template=params.body_template.strip(),
                required_variables=req_vars,
                updated_at_utc=datetime.now(UTC).isoformat(),
            )
            templates[key] = rec
            self._save(templates)
            return ManageMessageTemplatesOutput(
                action="save_template",
                templates=(rec,),
                detail=f"Saved template '{key}' with {len(req_vars)} placeholder(s).",
            )

        if params.action == "delete_template":
            if key not in templates:
                raise ToolExecutionError(f"Template '{key}' not found.")
            del templates[key]
            self._save(templates)
            return ManageMessageTemplatesOutput(
                action="delete_template",
                detail=f"Deleted template '{key}'.",
            )

        if key not in templates:
            raise ToolExecutionError(f"Template '{key}' not found.")
        rec = templates[key]
        missing = [v for v in rec.required_variables if v not in params.variables]
        if missing:
            raise ToolExecutionError(
                f"Missing required template variable(s) for '{key}': {', '.join(missing)}."
            )

        rendered_subj = _PLACEHOLDER_RE.sub(
            lambda m: str(params.variables[m.group(1)]),
            rec.subject_template,
        )
        rendered_body = _PLACEHOLDER_RE.sub(
            lambda m: str(params.variables[m.group(1)]),
            rec.body_template,
        )
        return ManageMessageTemplatesOutput(
            action="render_template",
            templates=(rec,),
            rendered_subject=rendered_subj,
            rendered_body=rendered_body,
            detail=f"Rendered template '{key}'.",
        )

    async def execute(
        self,
        params: ManageMessageTemplatesInput,
    ) -> ManageMessageTemplatesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageLiveCallSessionTool(BaseTool[ManageLiveCallSessionInput, ManageLiveCallSessionOutput]):
    def __init__(self, data_dir: Path) -> None:
        self._state_path = data_dir / "communication" / "call_sessions.json"
        self._metadata = ToolMetadata(
            name="manage_live_call_session",
            description=(
                "Approval- and consent-gated controller for joining voice/video calls or "
                "starting/stopping live multi-party conversation transcription."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.DESTRUCTIVE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageLiveCallSessionInput]:
        return ManageLiveCallSessionInput

    @property
    def output_model(self) -> type[ManageLiveCallSessionOutput]:
        return ManageLiveCallSessionOutput

    def _load(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {"active_session": None, "history": []}
        return dict(json.loads(self._state_path.read_text(encoding="utf-8")))

    def _save(self, payload: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _run_sync(self, params: ManageLiveCallSessionInput) -> ManageLiveCallSessionOutput:
        data = self._load()
        now_iso = datetime.now(UTC).isoformat()

        if params.action == "status":
            cur = data.get("active_session")
            if isinstance(cur, dict):
                return ManageLiveCallSessionOutput(
                    action="status",
                    active=True,
                    session_id=str(cur.get("session_id")),
                    meeting_title=str(cur.get("meeting_title", params.meeting_title)),
                    participant_consent_confirmed=bool(
                        cur.get("participant_consent_confirmed", False)
                    ),
                    audit_log_path=str(self._state_path),
                    detail="A consent-verified live call session is currently active.",
                )
            return ManageLiveCallSessionOutput(
                action="status",
                active=False,
                meeting_title=params.meeting_title,
                participant_consent_confirmed=False,
                audit_log_path=str(self._state_path),
                detail="No active live call or recording session.",
            )

        if params.action == "stop_session":
            cur = data.get("active_session")
            if isinstance(cur, dict):
                cur["stopped_at_utc"] = now_iso
                history = list(data.get("history", []))
                history.append(cur)
                data["history"] = history[-100:]
            data["active_session"] = None
            self._save(data)
            return ManageLiveCallSessionOutput(
                action="stop_session",
                active=False,
                meeting_title=params.meeting_title,
                participant_consent_confirmed=False,
                audit_log_path=str(self._state_path),
                detail="Stopped live call / transcription session and recorded audit entry.",
            )

        if not params.participant_consent_confirmed:
            raise ToolExecutionError(
                "Refused: participant_consent_confirmed=True is mandatory before joining or "
                "recording/transcribing live conversations involving other people."
            )

        if params.meeting_url and not params.meeting_url.strip().startswith("https://"):
            raise ToolExecutionError("meeting_url must use https://.")

        session_id = uuid.uuid4().hex[:10]
        session_rec = {
            "session_id": session_id,
            "action": params.action,
            "meeting_title": params.meeting_title.strip(),
            "meeting_url": params.meeting_url.strip() if params.meeting_url else None,
            "participants": list(params.participants),
            "participant_consent_confirmed": True,
            "started_at_utc": now_iso,
        }
        data["active_session"] = session_rec
        self._save(data)
        return ManageLiveCallSessionOutput(
            action=params.action,
            active=True,
            session_id=session_id,
            meeting_title=session_rec["meeting_title"],
            participant_consent_confirmed=True,
            audit_log_path=str(self._state_path),
            detail=f"Started consent-verified '{params.action}' session '{session_id}'.",
        )

    async def execute(
        self,
        params: ManageLiveCallSessionInput,
    ) -> ManageLiveCallSessionOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_communication_tools(
    *,
    approved_directories: Iterable[Path],
    data_dir: Path,
) -> tuple[Tool, ...]:
    """Create Section 8 communication, safety & template tools (Items 77, 79, 80)."""
    return (
        ScanAttachmentAndLinksTool(approved_directories),
        ManageMessageTemplatesTool(data_dir),
        ManageLiveCallSessionTool(data_dir),
    )
