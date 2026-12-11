"""Unit and persistence tests for SQLite DatabaseManager and ConversationRepository."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from aura.ai.contracts import MessageRole, TokenUsage
from aura.conversation import (
    ConversationNotFoundError,
    ConversationStatus,
    InvalidConversationDataError,
)
from aura.core.lifecycle import LifecycleManager, LifecycleState
from aura.storage import (
    ConversationRepository,
    DatabaseConfig,
    DatabaseConfigurationError,
    DatabaseManager,
    DatabaseStateError,
)


def _make_db(tmp_path: Path, filename: str = "aura.db") -> DatabaseManager:
    return DatabaseManager(DatabaseConfig(db_path=tmp_path / filename))


@pytest.mark.asyncio
async def test_database_manager_lazy_construction_and_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "aura.db"
    db = DatabaseManager(DatabaseConfig(db_path=db_path))

    assert db.name == "database_manager"
    assert not db.is_started
    assert not db_path.exists()

    with pytest.raises(DatabaseStateError, match="not started"):
        with db.session_scope():
            pass

    lifecycle = LifecycleManager()
    lifecycle.register(db)
    await lifecycle.start()

    assert lifecycle.state is LifecycleState.RUNNING
    assert db.is_started
    assert db_path.is_file()

    with db.session_scope() as session:
        fk_enabled = session.execute(text("PRAGMA foreign_keys")).scalar_one()
        journal_mode = session.execute(text("PRAGMA journal_mode")).scalar_one()
        revision = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    assert fk_enabled == 1
    assert str(journal_mode).lower() == "wal"
    assert revision == "0007_external_integrations"

    await lifecycle.shutdown()
    assert lifecycle.state is LifecycleState.STOPPED
    assert db.is_stopped

    with pytest.raises(DatabaseStateError, match="stopped"):
        await db.start()


def test_database_manager_rejects_invalid_config() -> None:
    with pytest.raises(DatabaseConfigurationError):
        DatabaseManager(config="not-a-config")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_conversation_crud_and_session_filtering(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    repo = ConversationRepository(db)
    await db.start()
    try:
        session_a = uuid4()
        session_b = uuid4()

        conv1 = await repo.create_conversation(title="  Python Notes  ", session_id=session_a)
        conv2 = await repo.create_conversation(title="System Checks", session_id=session_b)

        assert conv1.title == "Python Notes"
        assert conv1.session_id == session_a
        assert conv1.status is ConversationStatus.ACTIVE
        assert conv1.message_count == 0
        assert conv1.created_at.tzinfo is not None

        fetched = await repo.get_conversation(conv1.conversation_id)
        assert fetched == conv1

        all_convs = await repo.list_conversations()
        assert {c.conversation_id for c in all_convs} == {
            conv1.conversation_id,
            conv2.conversation_id,
        }

        only_a = await repo.list_conversations(session_id=session_a)
        assert [c.conversation_id for c in only_a] == [conv1.conversation_id]

        archived = await repo.update_conversation(
            conv1.conversation_id,
            title="Archived Notes",
            status=ConversationStatus.ARCHIVED,
        )
        assert archived.title == "Archived Notes"
        assert archived.status is ConversationStatus.ARCHIVED

        active_only = await repo.list_conversations(status=ConversationStatus.ACTIVE)
        assert [c.conversation_id for c in active_only] == [conv2.conversation_id]

        with pytest.raises(ConversationNotFoundError):
            await repo.get_conversation(uuid4())
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_message_persistence_ordering_whitespace_and_summary_checkpoints(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    repo = ConversationRepository(db)
    await db.start()
    try:
        conv = await repo.create_conversation(title="Code Help")
        m1 = await repo.append_message(
            conv.conversation_id,
            MessageRole.USER,
            "Show indented Python",
        )
        m2 = await repo.append_message(
            conv.conversation_id,
            MessageRole.ASSISTANT,
            "    def f():\n        return 1\n",
            provider_id="ollama",
            model_id="qwen2.5:3b",
            usage=TokenUsage(input_tokens=12, output_tokens=9, total_tokens=21),
        )
        m3 = await repo.append_message(
            conv.conversation_id,
            MessageRole.USER,
            "Explain line 2",
        )

        assert [m1.sequence, m2.sequence, m3.sequence] == [1, 2, 3]
        assert m2.content == "    def f():\n        return 1\n"
        assert m2.total_tokens == 21
        assert m2.created_at.tzinfo is not None

        after_first = await repo.get_messages(conv.conversation_id, after_sequence=1)
        assert [m.sequence for m in after_first] == [2, 3]

        recent = await repo.get_recent_messages(conv.conversation_id, limit=2)
        assert [m.sequence for m in recent] == [2, 3]

        updated = await repo.update_summary(
            conv.conversation_id,
            summary="User asked for a simple Python function.",
            through_sequence=2,
        )
        assert updated.summary == "User asked for a simple Python function."
        assert updated.summary_through_sequence == 2
        assert updated.message_count == 3

        with pytest.raises(InvalidConversationDataError, match="move backwards"):
            await repo.update_summary(
                conv.conversation_id,
                summary="Older summary",
                through_sequence=1,
            )

        with pytest.raises(InvalidConversationDataError, match="exceeds"):
            await repo.update_summary(
                conv.conversation_id,
                summary="Too far",
                through_sequence=99,
            )
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_search_messages_is_case_insensitive_and_escapes_sql_wildcards(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    repo = ConversationRepository(db)
    await db.start()
    try:
        conv1 = await repo.create_conversation(title="Math")
        conv2 = await repo.create_conversation(title="Discount")

        await repo.append_message(conv1.conversation_id, MessageRole.USER, "Solve 100% accuracy")
        await repo.append_message(conv1.conversation_id, MessageRole.ASSISTANT, "Use snake_case.")
        await repo.append_message(conv2.conversation_id, MessageRole.USER, "Solve 1000 problems")

        percent_hits = await repo.search_messages("100%")
        assert len(percent_hits) == 1
        assert percent_hits[0].conversation_id == conv1.conversation_id
        assert percent_hits[0].conversation_title == "Math"

        underscore_hits = await repo.search_messages("SNAKE_CASE")
        assert len(underscore_hits) == 1
        assert underscore_hits[0].sequence == 2

        scoped_hits = await repo.search_messages("solve", conversation_id=conv2.conversation_id)
        assert len(scoped_hits) == 1
        assert scoped_hits[0].conversation_id == conv2.conversation_id

        with pytest.raises(InvalidConversationDataError):
            await repo.search_messages("   ")
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_delete_conversation_cascades_messages_and_survives_restart(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "persistent.db"
    db1 = DatabaseManager(DatabaseConfig(db_path=db_file))
    repo1 = ConversationRepository(db1)
    await db1.start()

    conv_keep = await repo1.create_conversation(title="Keep Me")
    conv_drop = await repo1.create_conversation(title="Delete Me")
    await repo1.append_message(conv_keep.conversation_id, MessageRole.USER, "Still here")
    await repo1.append_message(conv_drop.conversation_id, MessageRole.USER, "Gone soon")
    await repo1.append_message(conv_drop.conversation_id, MessageRole.ASSISTANT, "Bye")

    await repo1.delete_conversation(conv_drop.conversation_id)
    with pytest.raises(ConversationNotFoundError):
        await repo1.delete_conversation(conv_drop.conversation_id)

    await db1.stop()

    # Reopen on a brand-new DatabaseManager instance to verify disk persistence.
    db2 = DatabaseManager(DatabaseConfig(db_path=db_file))
    repo2 = ConversationRepository(db2)
    await db2.start()
    try:
        remaining = await repo2.list_conversations()
        assert [c.conversation_id for c in remaining] == [conv_keep.conversation_id]
        assert remaining[0].message_count == 1

        messages = await repo2.get_messages(conv_keep.conversation_id)
        assert len(messages) == 1
        assert messages[0].content == "Still here"

        with db2.session_scope() as session:
            total_rows = session.execute(text("SELECT COUNT(*) FROM messages")).scalar_one()
        assert total_rows == 1
    finally:
        await db2.stop()
