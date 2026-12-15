"""Calendar and email productivity connector helpers for AURA AI."""

from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import smtplib
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.header import decode_header
from email.message import EmailMessage


@dataclass(frozen=True, slots=True)
class InboxMessage:
    """Normalized incoming email or calendar invite item."""

    message_id: str
    sender: str
    subject: str
    body: str
    urgent: bool = False


@dataclass(frozen=True, slots=True)
class TimeSlot:
    """Candidate available meeting window."""

    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class ImapSmtpConfig:
    """Connection parameters for IMAP inbox reading and SMTP reply sending."""

    imap_host: str
    smtp_host: str
    username: str
    password: str
    imap_port: int = 993
    smtp_port: int = 465
    use_ssl: bool = True


class ImapSmtpMailClient:
    """Async wrapper around stdlib imaplib/smtplib with explicit send approval gating."""

    def __init__(self, config: ImapSmtpConfig) -> None:
        self.config = config

    async def fetch_unread_messages(self, *, limit: int = 10) -> list[InboxMessage]:
        """Fetch up to limit UNSEEN messages from INBOX."""
        return await asyncio.to_thread(self._fetch_unread_sync, max(1, limit))

    def _fetch_unread_sync(self, limit: int) -> list[InboxMessage]:
        client: imaplib.IMAP4 = (
            imaplib.IMAP4_SSL(self.config.imap_host, self.config.imap_port)
            if self.config.use_ssl
            else imaplib.IMAP4(self.config.imap_host, self.config.imap_port)
        )
        try:
            client.login(self.config.username, self.config.password)
            client.select("INBOX")
            status, data = client.search(None, "UNSEEN")
            if status != "OK" or not data or not data[0]:
                return []
            raw_ids = data[0].split()[-limit:]
            messages: list[InboxMessage] = []
            for raw_id in raw_ids:
                msg_id = raw_id.decode("utf-8", errors="replace")
                f_status, msg_data = client.fetch(raw_id, "(RFC822)")
                if f_status != "OK" or not msg_data:
                    continue
                raw_bytes = b""
                for part in msg_data:
                    if isinstance(part, tuple) and len(part) >= 2:
                        raw_bytes = part[1]
                        break
                if not raw_bytes:
                    continue
                parsed = email.message_from_bytes(raw_bytes)
                sender = self._decode_header_value(parsed.get("From", ""))
                subject = self._decode_header_value(parsed.get("Subject", "(no subject)"))
                body = self._extract_plain_body(parsed)
                messages.append(
                    InboxMessage(
                        message_id=msg_id,
                        sender=sender,
                        subject=subject,
                        body=body,
                    )
                )
            return messages
        finally:
            try:
                client.logout()
            except imaplib.IMAP4.error, OSError:
                logging.getLogger(__name__).debug("IMAP logout cleanup ignored", exc_info=True)

    async def send_reply(
        self,
        *,
        to_addr: str,
        subject: str,
        body: str,
        approved: bool = False,
    ) -> None:
        """Send an outbound email reply only after explicit user approval."""
        if not approved:
            raise PermissionError("Outbound SMTP send requires explicit approval.")
        await asyncio.to_thread(self._send_reply_sync, to_addr, subject, body)

    def _send_reply_sync(self, to_addr: str, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["From"] = self.config.username
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(body)

        smtp_cls = smtplib.SMTP_SSL if self.config.use_ssl else smtplib.SMTP
        with smtp_cls(self.config.smtp_host, self.config.smtp_port) as server:
            server.login(self.config.username, self.config.password)
            server.send_message(msg)

    @staticmethod
    def _decode_header_value(raw: str) -> str:
        parts: list[str] = []
        for chunk, encoding in decode_header(raw):
            if isinstance(chunk, bytes):
                parts.append(chunk.decode(encoding or "utf-8", errors="replace"))
            else:
                parts.append(str(chunk))
        return "".join(parts).strip()

    @staticmethod
    def _extract_plain_body(parsed: email.message.Message) -> str:
        if parsed.is_multipart():
            for part in parsed.walk():
                if part.get_content_type() == "text/plain":
                    payload = part.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        charset = part.get_content_charset() or "utf-8"
                        return payload.decode(charset, errors="replace").strip()
            return ""
        payload = parsed.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = parsed.get_content_charset() or "utf-8"
            return payload.decode(charset, errors="replace").strip()
        return str(parsed.get_payload() or "").strip()


class ProductivityMailCalendarBridge:
    """Triage inbox messages, draft replies, find open slots, and build meeting briefs."""

    def triage_inbox(self, messages: list[InboxMessage]) -> dict[str, list[InboxMessage]]:
        """Partition messages into urgent action items and standard triage items."""
        urgent: list[InboxMessage] = []
        normal: list[InboxMessage] = []
        for msg in messages:
            combined = f"{msg.subject} {msg.body}".lower()
            if msg.urgent or any(k in combined for k in ("urgent", "asap", "deadline", "today")):
                urgent.append(msg)
            else:
                normal.append(msg)
        return {"urgent": urgent, "normal": normal}

    def draft_reply(self, message: InboxMessage, *, tone: str = "concise") -> str:
        """Create a draft response referencing the incoming subject without sending."""
        return (
            f"[{tone.upper()} DRAFT] Re: {message.subject}\n"
            f"Hi {message.sender},\n\n"
            f"Thanks for the update on '{message.subject}'. "
            "I have reviewed it and will follow up shortly."
        )

    def find_free_slots(
        self,
        *,
        window_start: datetime,
        window_end: datetime,
        busy_intervals: list[tuple[datetime, datetime]],
        duration_minutes: int = 30,
    ) -> list[TimeSlot]:
        """Compute free windows of at least duration_minutes in [window_start, window_end]."""
        needed = timedelta(minutes=max(5, duration_minutes))
        sorted_busy = sorted(
            (max(s, window_start), min(e, window_end))
            for s, e in busy_intervals
            if e > window_start and s < window_end
        )
        slots: list[TimeSlot] = []
        cursor = window_start
        for b_start, b_end in sorted_busy:
            if b_start > cursor and (b_start - cursor) >= needed:
                slots.append(TimeSlot(start=cursor, end=b_start))
            if b_end > cursor:
                cursor = b_end
        if window_end > cursor and (window_end - cursor) >= needed:
            slots.append(TimeSlot(start=cursor, end=window_end))
        return slots

    def build_meeting_brief(
        self,
        *,
        title: str,
        attendees: list[str],
        agenda_points: list[str],
        prior_notes: list[str] | None = None,
    ) -> str:
        """Assemble a structured pre-meeting brief from agenda items and prior notes."""
        attendee_line = ", ".join(attendees) if attendees else "None listed"
        agenda_lines = "\n".join(f"- {item}" for item in agenda_points) or "- General check-in"
        notes_list = prior_notes or []
        notes_lines = "\n".join(f"- {n}" for n in notes_list) or "- No prior context notes."
        return (
            f"# Meeting Brief: {title}\n"
            f"**Attendees:** {attendee_line}\n\n"
            f"## Agenda\n{agenda_lines}\n\n"
            f"## Relevant Context & Prior Notes\n{notes_lines}"
        )
