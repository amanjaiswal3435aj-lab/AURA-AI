"""Async repository layer for persistent conversations and message history."""

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from aura.ai.contracts import MessageRole, TokenUsage
from aura.conversation.contracts import (
    ConversationMessage,
    ConversationRecord,
    ConversationSearchHit,
    ConversationStatus,
)
from aura.conversation.exceptions import (
    ConversationNotFoundError,
    InvalidConversationDataError,
)
from aura.storage.database import DatabaseManager
from aura.storage.models import ConversationRow, MessageRow

_UNSET: Any = object()


def _escape_like_pattern(text: str) -> str:
    """Escape SQL LIKE wildcard characters so user search input is literal."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_snippet(content: str, query: str, max_length: int = 160) -> str:
    """Return a concise excerpt centered around the first case-insensitive match."""
    if len(content) <= max_length:
        return content

    idx = content.lower().find(query.lower())
    if idx < 0:
        return content[:max_length].rstrip() + "..."

    half_window = max(20, (max_length - len(query)) // 2)
    start = max(0, idx - half_window)
    end = min(len(content), start + max_length)
    start = max(0, end - max_length)

    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(content) else ""
    return f"{prefix}{content[start:end]}{suffix}"


class ConversationRepository:
    """Persist, query, search, and delete conversations through DatabaseManager."""

    def __init__(self, database: DatabaseManager) -> None:
        self._database = database

    @staticmethod
    def _to_record(row: ConversationRow, message_count: int) -> ConversationRecord:
        return ConversationRecord(
            conversation_id=UUID(row.id),
            session_id=UUID(row.session_id) if row.session_id is not None else None,
            title=row.title,
            status=ConversationStatus(row.status),
            summary=row.summary,
            summary_through_sequence=row.summary_through_sequence,
            message_count=message_count,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _to_message(row: MessageRow) -> ConversationMessage:
        return ConversationMessage(
            message_id=UUID(row.id),
            conversation_id=UUID(row.conversation_id),
            sequence=row.sequence,
            role=MessageRole(row.role),
            content=row.content,
            provider_id=row.provider_id,
            model_id=row.model_id,
            input_tokens=row.input_tokens,
            output_tokens=row.output_tokens,
            total_tokens=row.total_tokens,
            created_at=row.created_at,
        )

    @staticmethod
    def _normalize_title(title: str | None) -> str | None:
        if title is None:
            return None
        stripped = title.strip()
        if not stripped:
            raise InvalidConversationDataError("Conversation title must not be blank.")
        if len(stripped) > 200:
            raise InvalidConversationDataError(
                "Conversation title must not exceed 200 characters."
            )
        return stripped

    @staticmethod
    def _count_messages(session: Session, conversation_id: str) -> int:
        count = session.scalar(
            select(func.count(MessageRow.id)).where(
                MessageRow.conversation_id == conversation_id
            )
        )
        return int(count or 0)

    def _get_row_or_raise(self, session: Session, conversation_id: UUID) -> ConversationRow:
        row = session.get(ConversationRow, str(conversation_id))
        if row is None:
            raise ConversationNotFoundError(conversation_id)
        return row

    async def create_conversation(
        self,
        *,
        title: str | None = None,
        session_id: UUID | None = None,
        conversation_id: UUID | None = None,
    ) -> ConversationRecord:
        """Create and persist a new conversation record."""
        normalized_title = self._normalize_title(title)
        if session_id is not None and not isinstance(session_id, UUID):
            raise InvalidConversationDataError("session_id must be a UUID instance.")
        if conversation_id is not None and not isinstance(conversation_id, UUID):
            raise InvalidConversationDataError("conversation_id must be a UUID instance.")

        resolved_id = conversation_id or uuid4()

        def _create() -> ConversationRecord:
            now = datetime.now(UTC)
            with self._database.session_scope() as session:
                if session.get(ConversationRow, str(resolved_id)) is not None:
                    raise InvalidConversationDataError(
                        f"Conversation '{resolved_id}' already exists."
                    )
                row = ConversationRow(
                    id=str(resolved_id),
                    session_id=str(session_id) if session_id is not None else None,
                    title=normalized_title,
                    status=ConversationStatus.ACTIVE.value,
                    summary=None,
                    summary_through_sequence=0,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
                return self._to_record(row, message_count=0)

        return await asyncio.to_thread(_create)

    async def get_conversation(self, conversation_id: UUID) -> ConversationRecord:
        """Fetch one persisted conversation by its UUID."""

        def _get() -> ConversationRecord:
            with self._database.session_scope() as session:
                row = self._get_row_or_raise(session, conversation_id)
                count = self._count_messages(session, row.id)
                return self._to_record(row, message_count=count)

        return await asyncio.to_thread(_get)

    async def list_conversations(
        self,
        *,
        session_id: UUID | None = None,
        status: ConversationStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[ConversationRecord, ...]:
        """List conversations ordered by most recently updated first."""
        if limit < 1 or limit > 500:
            raise InvalidConversationDataError("limit must be between 1 and 500.")
        if offset < 0:
            raise InvalidConversationDataError("offset must be non-negative.")

        def _list() -> tuple[ConversationRecord, ...]:
            with self._database.session_scope() as session:
                count_subquery = (
                    select(
                        MessageRow.conversation_id.label("conv_id"),
                        func.count(MessageRow.id).label("msg_count"),
                    )
                    .group_by(MessageRow.conversation_id)
                    .subquery()
                )
                stmt = (
                    select(
                        ConversationRow,
                        func.coalesce(count_subquery.c.msg_count, 0),
                    )
                    .outerjoin(
                        count_subquery,
                        ConversationRow.id == count_subquery.c.conv_id,
                    )
                    .order_by(ConversationRow.updated_at.desc(), ConversationRow.id.asc())
                    .limit(limit)
                    .offset(offset)
                )
                if session_id is not None:
                    stmt = stmt.where(ConversationRow.session_id == str(session_id))
                if status is not None:
                    stmt = stmt.where(ConversationRow.status == status.value)

                rows = session.execute(stmt).all()
                return tuple(self._to_record(row, int(count)) for row, count in rows)

        return await asyncio.to_thread(_list)

    async def update_conversation(
        self,
        conversation_id: UUID,
        *,
        title: str | None = _UNSET,
        status: ConversationStatus = _UNSET,
        session_id: UUID | None = _UNSET,
    ) -> ConversationRecord:
        """Update conversation metadata fields atomically."""
        normalized_title = (
            _UNSET if title is _UNSET else self._normalize_title(title)
        )
        if status is not _UNSET and not isinstance(status, ConversationStatus):
            raise InvalidConversationDataError("status must be a ConversationStatus.")
        if (
            session_id is not _UNSET
            and session_id is not None
            and not isinstance(session_id, UUID)
        ):
            raise InvalidConversationDataError("session_id must be a UUID or None.")

        def _update() -> ConversationRecord:
            with self._database.session_scope() as session:
                row = self._get_row_or_raise(session, conversation_id)
                if normalized_title is not _UNSET:
                    row.title = normalized_title
                if status is not _UNSET:
                    row.status = status.value
                if session_id is not _UNSET:
                    row.session_id = str(session_id) if session_id is not None else None
                row.updated_at = datetime.now(UTC)
                session.flush()
                count = self._count_messages(session, row.id)
                return self._to_record(row, message_count=count)

        return await asyncio.to_thread(_update)

    async def update_summary(
        self,
        conversation_id: UUID,
        *,
        summary: str,
        through_sequence: int,
    ) -> ConversationRecord:
        """Persist a rolling conversation summary checkpoint."""
        cleaned_summary = summary.strip()
        if not cleaned_summary:
            raise InvalidConversationDataError("Summary text must not be empty.")
        if through_sequence < 1:
            raise InvalidConversationDataError("through_sequence must be >= 1.")

        def _update_summary() -> ConversationRecord:
            with self._database.session_scope() as session:
                row = self._get_row_or_raise(session, conversation_id)
                max_seq = int(
                    session.scalar(
                        select(func.coalesce(func.max(MessageRow.sequence), 0)).where(
                            MessageRow.conversation_id == row.id
                        )
                    )
                    or 0
                )
                if through_sequence > max_seq:
                    raise InvalidConversationDataError(
                        f"through_sequence ({through_sequence}) exceeds latest "
                        f"message sequence ({max_seq})."
                    )
                if through_sequence < row.summary_through_sequence:
                    raise InvalidConversationDataError(
                        "Summary checkpoint sequence cannot move backwards."
                    )

                row.summary = cleaned_summary
                row.summary_through_sequence = through_sequence
                row.updated_at = datetime.now(UTC)
                session.flush()
                count = self._count_messages(session, row.id)
                return self._to_record(row, message_count=count)

        return await asyncio.to_thread(_update_summary)

    async def append_message(
        self,
        conversation_id: UUID,
        role: MessageRole,
        content: str,
        *,
        provider_id: str | None = None,
        model_id: str | None = None,
        usage: TokenUsage | None = None,
        message_id: UUID | None = None,
    ) -> ConversationMessage:
        """Append one ordered message to a conversation preserving exact whitespace."""
        if not isinstance(role, MessageRole):
            raise InvalidConversationDataError("role must be a MessageRole value.")
        if not isinstance(content, str) or not content.strip():
            raise InvalidConversationDataError("Message content must not be empty.")
        if message_id is not None and not isinstance(message_id, UUID):
            raise InvalidConversationDataError("message_id must be a UUID instance.")

        resolved_message_id = message_id or uuid4()

        def _append() -> ConversationMessage:
            now = datetime.now(UTC)
            with self._database.session_scope() as session:
                conv = self._get_row_or_raise(session, conversation_id)
                max_seq = int(
                    session.scalar(
                        select(func.coalesce(func.max(MessageRow.sequence), 0)).where(
                            MessageRow.conversation_id == conv.id
                        )
                    )
                    or 0
                )
                next_seq = max_seq + 1
                row = MessageRow(
                    id=str(resolved_message_id),
                    conversation_id=conv.id,
                    sequence=next_seq,
                    role=role.value,
                    content=content,
                    provider_id=provider_id,
                    model_id=model_id,
                    input_tokens=usage.input_tokens if usage is not None else None,
                    output_tokens=usage.output_tokens if usage is not None else None,
                    total_tokens=usage.total_tokens if usage is not None else None,
                    created_at=now,
                )
                session.add(row)
                conv.updated_at = now
                session.flush()
                return self._to_message(row)

        return await asyncio.to_thread(_append)

    async def get_messages(
        self,
        conversation_id: UUID,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> tuple[ConversationMessage, ...]:
        """Retrieve ordered conversation messages after an optional sequence number."""
        if after_sequence < 0:
            raise InvalidConversationDataError("after_sequence must be non-negative.")
        if limit is not None and limit < 1:
            raise InvalidConversationDataError("limit must be >= 1.")

        def _get_messages() -> tuple[ConversationMessage, ...]:
            with self._database.session_scope() as session:
                self._get_row_or_raise(session, conversation_id)
                stmt = (
                    select(MessageRow)
                    .where(
                        MessageRow.conversation_id == str(conversation_id),
                        MessageRow.sequence > after_sequence,
                    )
                    .order_by(MessageRow.sequence.asc())
                )
                if limit is not None:
                    stmt = stmt.limit(limit)
                rows = session.scalars(stmt).all()
                return tuple(self._to_message(row) for row in rows)

        return await asyncio.to_thread(_get_messages)

    async def get_recent_messages(
        self,
        conversation_id: UUID,
        *,
        limit: int,
    ) -> tuple[ConversationMessage, ...]:
        """Retrieve the latest N messages returned in chronological order."""
        if limit < 1:
            raise InvalidConversationDataError("limit must be >= 1.")

        def _get_recent() -> tuple[ConversationMessage, ...]:
            with self._database.session_scope() as session:
                self._get_row_or_raise(session, conversation_id)
                stmt = (
                    select(MessageRow)
                    .where(MessageRow.conversation_id == str(conversation_id))
                    .order_by(MessageRow.sequence.desc())
                    .limit(limit)
                )
                rows = list(session.scalars(stmt).all())
                rows.reverse()
                return tuple(self._to_message(row) for row in rows)

        return await asyncio.to_thread(_get_recent)

    async def search_messages(
        self,
        query: str,
        *,
        conversation_id: UUID | None = None,
        limit: int = 20,
    ) -> tuple[ConversationSearchHit, ...]:
        """Search persisted message content using escaped case-insensitive matching."""
        cleaned = query.strip()
        if not cleaned:
            raise InvalidConversationDataError("Search query must not be empty.")
        if limit < 1 or limit > 200:
            raise InvalidConversationDataError("limit must be between 1 and 200.")

        escaped = _escape_like_pattern(cleaned)
        pattern = f"%{escaped}%"

        def _search() -> tuple[ConversationSearchHit, ...]:
            with self._database.session_scope() as session:
                if conversation_id is not None:
                    self._get_row_or_raise(session, conversation_id)

                stmt = (
                    select(MessageRow, ConversationRow.title)
                    .join(
                        ConversationRow,
                        ConversationRow.id == MessageRow.conversation_id,
                    )
                    .where(
                        func.lower(MessageRow.content).like(
                            pattern.lower(),
                            escape="\\",
                        )
                    )
                    .order_by(MessageRow.created_at.desc(), MessageRow.sequence.desc())
                    .limit(limit)
                )
                if conversation_id is not None:
                    stmt = stmt.where(MessageRow.conversation_id == str(conversation_id))

                rows = session.execute(stmt).all()
                return tuple(
                    ConversationSearchHit(
                        conversation_id=UUID(message_row.conversation_id),
                        conversation_title=conv_title,
                        message_id=UUID(message_row.id),
                        sequence=message_row.sequence,
                        role=MessageRole(message_row.role),
                        snippet=_build_snippet(message_row.content, cleaned),
                        created_at=message_row.created_at,
                    )
                    for message_row, conv_title in rows
                )

        return await asyncio.to_thread(_search)

    async def delete_conversation(self, conversation_id: UUID) -> None:
        """Delete a conversation and cascade-delete all of its messages."""

        def _delete() -> None:
            with self._database.session_scope() as session:
                row = self._get_row_or_raise(session, conversation_id)
                session.delete(row)

        await asyncio.to_thread(_delete)

    async def delete_conversations_by_session(self, session_id: UUID) -> int:
        """Delete all conversations linked to a session ID and return deleted count."""

        def _delete_by_session() -> int:
            with self._database.session_scope() as session:
                result = session.execute(
                    delete(ConversationRow).where(
                        ConversationRow.session_id == str(session_id)
                    )
                )
                return int(result.rowcount or 0)

        return await asyncio.to_thread(_delete_by_session)
