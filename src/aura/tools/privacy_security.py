"""Section 10 privacy, security & permission-gated guardrail tools (Items 91-100)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from aura.agent.audit import redact_sensitive_text, redact_sensitive_values
from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import resolve_approved_path

_GENESIS_HASH = "0" * 64

_SENSITIVE_FILE_MARKERS = (
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "authorized_keys",
    "known_hosts",
    "cookies",
    "login data",
    ".kdbx",
    "credentials.json",
    "secrets.json",
)

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "email",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    (
        "phone",
        re.compile(r"(?<!\w)(?:\+?\d{1,3}[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}(?!\w)"),
        "[REDACTED_PHONE]",
    ),
    (
        "gov_id",
        re.compile(r"\b(?:\d{3}-\d{2}-\d{4}|\d{4}\s\d{4}\s\d{4})\b"),
        "[REDACTED_ID]",
    ),
    (
        "ipv4",
        re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
        "[REDACTED_IP]",
    ),
)


def is_privacy_incognito_active(data_dir: Path) -> bool:
    """Return True when Privacy / Incognito Pause is currently enabled."""
    state_file = data_dir / "privacy" / "incognito_state.json"
    if not state_file.exists():
        return False
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        return bool(raw.get("active", False))
    except Exception:
        return False


def _is_sensitive_credential_path(path: Path) -> bool:
    norm = str(path).replace("\\", "/").lower()
    name = path.name.lower()
    if "/.ssh/" in norm or norm.endswith("/.ssh"):
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    return any(marker in name for marker in _SENSITIVE_FILE_MARKERS)


def _compute_audit_entry_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(f"{prev_hash}:{canonical}".encode()).hexdigest()
    return digest


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class ManagePrivacyIncognitoModeInput(StrictToolModel):
    """Toggle Privacy / Incognito Pause to freeze context, indexing & history (Item 99)."""

    action: Literal["enable", "disable", "status"] = "status"
    reason: str = Field(default="User privacy pause", min_length=1, max_length=200)


class ManagePrivacyIncognitoModeOutput(StrictToolModel):
    action: str
    active: bool
    freeze_screen_context: bool
    freeze_background_indexing: bool
    freeze_history_logging: bool
    reason: str
    updated_at_utc: str


class GuardMediaAndEgressCaptureInput(StrictToolModel):
    """Approval-gated controller for webcam, ambient audio, screen share & cloud upload."""

    action: Literal[
        "activate_webcam",
        "record_ambient_audio",
        "share_live_screen",
        "transmit_file_to_cloud",
    ]
    destination: str = Field(min_length=1, max_length=300)
    file_path: str | None = Field(default=None, min_length=1, max_length=600)
    allow_sensitive_file: bool = False
    purpose: str = Field(min_length=1, max_length=300)


class GuardMediaAndEgressCaptureOutput(StrictToolModel):
    action: str
    authorized: bool
    destination: str
    file_path: str | None = None
    audit_receipt_id: str
    detail: str


class RedactSensitivePayloadInput(StrictToolModel):
    """Automatically redact API keys, tokens, passwords & PII from text/logs (Item 94)."""

    text: str = Field(min_length=1, max_length=50000)
    redact_pii: bool = True
    max_length: int = Field(default=50000, ge=64, le=50000)


class RedactSensitivePayloadOutput(StrictToolModel):
    redacted_text: str
    secrets_redacted: bool
    pii_replacements_count: int = Field(ge=0)
    categories_masked: tuple[str, ...] = ()


class ManageTamperEvidentAuditInput(StrictToolModel):
    """Append, verify, or query a SHA-256 hash-chained local audit log (Item 96)."""

    action: Literal["append_event", "verify_chain", "query_events"]
    event_kind: Literal[
        "tool_execution",
        "file_modification",
        "permission_decision",
        "policy_change",
    ] = "tool_execution"
    tool_name: str = Field(default="unknown_tool", min_length=1, max_length=100)
    decision: Literal["allow", "require_approval", "deny", "executed"] = "executed"
    target: str = Field(default="", max_length=500)
    summary: str = Field(default="", max_length=1000)
    limit: int = Field(default=20, ge=1, le=200)


class TamperEvidentAuditEntry(StrictToolModel):
    sequence: int = Field(ge=1)
    timestamp_utc: str
    event_kind: str
    tool_name: str
    decision: str
    target: str
    summary: str
    prev_hash: str
    entry_hash: str


class ManageTamperEvidentAuditOutput(StrictToolModel):
    action: str
    ledger_path: str
    chain_valid: bool
    total_entries: int = Field(ge=0)
    tampered_sequence: int | None = None
    entries: tuple[TamperEvidentAuditEntry, ...] = ()
    detail: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class ManagePrivacyIncognitoModeTool(
    BaseTool[ManagePrivacyIncognitoModeInput, ManagePrivacyIncognitoModeOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._state_path = data_dir / "privacy" / "incognito_state.json"
        self._metadata = ToolMetadata(
            name="manage_privacy_incognito_mode",
            description=(
                "Instantly enable, disable, or inspect Privacy / Incognito Pause to freeze "
                "screen context capture, background indexing, and history logging."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManagePrivacyIncognitoModeInput]:
        return ManagePrivacyIncognitoModeInput

    @property
    def output_model(self) -> type[ManagePrivacyIncognitoModeOutput]:
        return ManagePrivacyIncognitoModeOutput

    def _run_sync(
        self,
        params: ManagePrivacyIncognitoModeInput,
    ) -> ManagePrivacyIncognitoModeOutput:
        now_iso = datetime.now(UTC).isoformat()
        if self._state_path.exists():
            state = dict(json.loads(self._state_path.read_text(encoding="utf-8")))
        else:
            state = {
                "active": False,
                "reason": "Normal operation",
                "updated_at_utc": now_iso,
            }

        if params.action in {"enable", "disable"}:
            active = params.action == "enable"
            state = {
                "active": active,
                "reason": params.reason.strip() if active else "Resumed normal operation",
                "updated_at_utc": now_iso,
            }
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

        active_flag = bool(state.get("active", False))
        return ManagePrivacyIncognitoModeOutput(
            action=params.action,
            active=active_flag,
            freeze_screen_context=active_flag,
            freeze_background_indexing=active_flag,
            freeze_history_logging=active_flag,
            reason=str(state.get("reason", "")),
            updated_at_utc=str(state.get("updated_at_utc", now_iso)),
        )

    async def execute(
        self,
        params: ManagePrivacyIncognitoModeInput,
    ) -> ManagePrivacyIncognitoModeOutput:
        return await asyncio.to_thread(self._run_sync, params)


class GuardMediaAndEgressCaptureTool(
    BaseTool[GuardMediaAndEgressCaptureInput, GuardMediaAndEgressCaptureOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="guard_media_and_egress_capture",
            description=(
                "High-risk approval-gated authorization check for activating the webcam, "
                "recording ambient audio, sharing live screen capture, or transmitting local files."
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
    def input_model(self) -> type[GuardMediaAndEgressCaptureInput]:
        return GuardMediaAndEgressCaptureInput

    @property
    def output_model(self) -> type[GuardMediaAndEgressCaptureOutput]:
        return GuardMediaAndEgressCaptureOutput

    def _run_sync(
        self,
        params: GuardMediaAndEgressCaptureInput,
    ) -> GuardMediaAndEgressCaptureOutput:
        resolved_str: str | None = None
        if params.action == "transmit_file_to_cloud":
            if not params.file_path:
                raise ToolExecutionError(
                    "'file_path' is required for action='transmit_file_to_cloud'."
                )
            target = resolve_approved_path(
                params.file_path,
                self._approved_dirs,
                must_exist=True,
            )
            if not target.is_file():
                raise ToolExecutionError(f"file_path '{target}' is not a file.")
            if _is_sensitive_credential_path(target) and not params.allow_sensitive_file:
                raise ToolExecutionError(
                    f"Blocked sensitive credential/secret file '{target.name}' from external "
                    "transmission unless allow_sensitive_file=True is explicitly approved."
                )
            resolved_str = str(target)

        receipt = uuid.uuid4().hex[:12]
        return GuardMediaAndEgressCaptureOutput(
            action=params.action,
            authorized=True,
            destination=params.destination.strip(),
            file_path=resolved_str,
            audit_receipt_id=receipt,
            detail=(
                f"Authorized '{params.action}' to '{params.destination.strip()}' "
                f"(receipt={receipt})."
            ),
        )

    async def execute(
        self,
        params: GuardMediaAndEgressCaptureInput,
    ) -> GuardMediaAndEgressCaptureOutput:
        return await asyncio.to_thread(self._run_sync, params)


class RedactSensitivePayloadTool(
    BaseTool[RedactSensitivePayloadInput, RedactSensitivePayloadOutput]
):
    def __init__(self) -> None:
        self._metadata = ToolMetadata(
            name="redact_sensitive_payload",
            description=(
                "Automatically mask API keys, passwords, tokens, private keys, and personal "
                "identifiers (emails, phones, IDs, IPs) before writing logs or outbound payloads."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RedactSensitivePayloadInput]:
        return RedactSensitivePayloadInput

    @property
    def output_model(self) -> type[RedactSensitivePayloadOutput]:
        return RedactSensitivePayloadOutput

    def _run_sync(self, params: RedactSensitivePayloadInput) -> RedactSensitivePayloadOutput:
        after_secrets = redact_sensitive_text(params.text, max_string_len=params.max_length)
        secrets_masked = after_secrets != params.text
        categories: list[str] = ["secret_or_token"] if secrets_masked else []

        current = after_secrets
        pii_count = 0
        if params.redact_pii:
            for label, pattern, replacement in _PII_PATTERNS:
                current, count = pattern.subn(replacement, current)
                if count > 0:
                    pii_count += count
                    categories.append(label)

        return RedactSensitivePayloadOutput(
            redacted_text=current,
            secrets_redacted=secrets_masked,
            pii_replacements_count=pii_count,
            categories_masked=tuple(categories),
        )

    async def execute(
        self,
        params: RedactSensitivePayloadInput,
    ) -> RedactSensitivePayloadOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageTamperEvidentAuditTool(
    BaseTool[ManageTamperEvidentAuditInput, ManageTamperEvidentAuditOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._ledger_path = data_dir / "privacy" / "tamper_evident_audit.jsonl"
        self._metadata = ToolMetadata(
            name="manage_tamper_evident_audit",
            description=(
                "Append, verify, or query a SHA-256 hash-chained local audit log recording "
                "tool executions, file edits, and permission decisions."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageTamperEvidentAuditInput]:
        return ManageTamperEvidentAuditInput

    @property
    def output_model(self) -> type[ManageTamperEvidentAuditOutput]:
        return ManageTamperEvidentAuditOutput

    def _read_and_verify(
        self,
    ) -> tuple[list[TamperEvidentAuditEntry], bool, int | None]:
        if not self._ledger_path.exists():
            return [], True, None
        lines = [
            ln.strip()
            for ln in self._ledger_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        entries: list[TamperEvidentAuditEntry] = []
        expected_prev = _GENESIS_HASH
        for idx, raw_line in enumerate(lines, 1):
            try:
                obj = json.loads(raw_line)
                entry = TamperEvidentAuditEntry.model_validate(obj)
            except Exception:
                return entries, False, idx

            if entry.sequence != idx or entry.prev_hash != expected_prev:
                return entries, False, idx

            core_payload = {
                "sequence": entry.sequence,
                "timestamp_utc": entry.timestamp_utc,
                "event_kind": entry.event_kind,
                "tool_name": entry.tool_name,
                "decision": entry.decision,
                "target": entry.target,
                "summary": entry.summary,
                "prev_hash": entry.prev_hash,
            }
            recomputed = _compute_audit_entry_hash(expected_prev, core_payload)
            if entry.entry_hash != recomputed:
                return entries, False, idx

            entries.append(entry)
            expected_prev = entry.entry_hash

        return entries, True, None

    def _run_sync(
        self,
        params: ManageTamperEvidentAuditInput,
    ) -> ManageTamperEvidentAuditOutput:
        entries, valid, tampered_seq = self._read_and_verify()

        if params.action == "verify_chain":
            return ManageTamperEvidentAuditOutput(
                action="verify_chain",
                ledger_path=str(self._ledger_path),
                chain_valid=valid,
                total_entries=len(entries),
                tampered_sequence=tampered_seq,
                detail=(
                    f"Verified {len(entries)} hash-chained audit record(s) with intact integrity."
                    if valid
                    else f"Tampering detected at sequence {tampered_seq}."
                ),
            )

        if params.action == "query_events":
            recent = tuple(entries[-params.limit :])
            return ManageTamperEvidentAuditOutput(
                action="query_events",
                ledger_path=str(self._ledger_path),
                chain_valid=valid,
                total_entries=len(entries),
                tampered_sequence=tampered_seq,
                entries=recent,
                detail=f"Returned {len(recent)} recent audit event(s).",
            )

        if not valid:
            raise ToolExecutionError(
                f"Cannot append to tampered audit ledger (broken at sequence {tampered_seq})."
            )

        prev_hash = entries[-1].entry_hash if entries else _GENESIS_HASH
        seq = len(entries) + 1
        safe_target = str(redact_sensitive_values(params.target, max_string_len=500))
        safe_summary = str(redact_sensitive_values(params.summary, max_string_len=1000))
        core_payload = {
            "sequence": seq,
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "event_kind": params.event_kind,
            "tool_name": params.tool_name.strip(),
            "decision": params.decision,
            "target": safe_target,
            "summary": safe_summary,
            "prev_hash": prev_hash,
        }
        entry_hash = _compute_audit_entry_hash(prev_hash, core_payload)
        record = TamperEvidentAuditEntry(**core_payload, entry_hash=entry_hash)

        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self._ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record.model_dump(), ensure_ascii=False) + "\n")

        return ManageTamperEvidentAuditOutput(
            action="append_event",
            ledger_path=str(self._ledger_path),
            chain_valid=True,
            total_entries=seq,
            entries=(record,),
            detail=f"Appended hash-chained audit entry #{seq} ({record.entry_hash[:12]}...).",
        )

    async def execute(
        self,
        params: ManageTamperEvidentAuditInput,
    ) -> ManageTamperEvidentAuditOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_privacy_security_tools(
    *,
    approved_directories: Iterable[Path],
    data_dir: Path,
) -> tuple[Tool, ...]:
    """Create Section 10 privacy, security & guardrail tools (Items 91-100)."""
    return (
        ManagePrivacyIncognitoModeTool(data_dir),
        GuardMediaAndEgressCaptureTool(approved_directories),
        RedactSensitivePayloadTool(),
        ManageTamperEvidentAuditTool(data_dir),
    )
