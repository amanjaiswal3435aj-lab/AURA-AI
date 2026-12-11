"""Verification tests for S7: repo hygiene, dependency pins, and Alembic/SQLite integrity."""

import sqlite3
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Boolean, DateTime, Integer, Table, create_engine, insert, inspect, text
from sqlalchemy.exc import IntegrityError

from aura.storage import DatabaseConfig, DatabaseManager
from aura.storage.database import ALEMBIC_DIR
from aura.storage.models import ConversationRow, MessageRow

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_table_values(table: Table, overrides: dict[str, Any]) -> dict[str, Any]:
    """Build a valid insert mapping for a SQLAlchemy table without hardcoding optional columns."""
    values: dict[str, Any] = {}
    for col in table.columns:
        if col.name in overrides:
            values[col.name] = overrides[col.name]
            continue
        if col.default is not None or col.server_default is not None or col.nullable:
            continue
        col_type = col.type
        if isinstance(col_type, Boolean):
            values[col.name] = False
        elif isinstance(col_type, Integer):
            values[col.name] = 1
        elif isinstance(col_type, DateTime) or col_type.__class__.__name__ == "UTCDateTime":
            values[col.name] = datetime.now(UTC)
        else:
            values[col.name] = "test"
    return values


def test_repo_hygiene_gitattributes_gitignore_pins_and_no_zero_byte_tests() -> None:
    gitattributes = _REPO_ROOT / ".gitattributes"
    assert gitattributes.is_file(), ".gitattributes must exist at repository root."
    attr_text = gitattributes.read_text(encoding="utf-8")
    assert "* text=auto" in attr_text
    assert "*.py text eol=lf" in attr_text

    gitignore = _REPO_ROOT / ".gitignore"
    assert gitignore.is_file()
    ignore_lines = {line.strip() for line in gitignore.read_text(encoding="utf-8").splitlines()}
    assert "backups/" in ignore_lines
    assert ".env" in ignore_lines

    pyproject = _REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    runtime_deps = data["project"]["dependencies"]
    dev_deps = data["dependency-groups"]["dev"]
    for spec in (*runtime_deps, *dev_deps):
        assert "==" in spec, f"Dependency '{spec}' must use an exact '==' pin."
        assert ">=" not in spec, f"Dependency '{spec}' must not use a loose '>=' pin."

    zero_byte_tests = [
        p
        for p in (_REPO_ROOT / "tests").rglob("test_*.py")
        if p.is_file() and p.stat().st_size == 0
    ]
    assert zero_byte_tests == [], f"Found 0-byte test files: {zero_byte_tests}"


@pytest.mark.asyncio
async def test_sqlite_wal_fk_atomic_rollback_and_alembic_upgrade_downgrade_cycle(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "s7_integrity.db"
    db = DatabaseManager(DatabaseConfig(db_path=db_path))
    await db.start()
    try:
        # 1. Verify WAL journal mode and foreign_keys enforcement on live SQLite connection.
        with db.session_scope() as session:
            journal_mode = session.execute(text("PRAGMA journal_mode")).scalar_one()
            fk_enabled = session.execute(text("PRAGMA foreign_keys")).scalar_one()
            assert str(journal_mode).lower() == "wal"
            assert int(fk_enabled) == 1

            # 2. Verify FK violation rejects orphan message rows.
            orphan_values = _build_table_values(
                MessageRow.__table__,
                {
                    "id": "m-orphan-1",
                    "conversation_id": "nonexistent-conv",
                    "role": "user",
                    "content": "hi",
                },
            )
            with pytest.raises(IntegrityError):
                session.execute(insert(MessageRow.__table__).values(**orphan_values))
                session.flush()
            session.rollback()

        # 3. Verify atomic session_scope rollback on exception leaves 0 partial rows.
        conv_values = _build_table_values(
            ConversationRow.__table__,
            {
                "id": "conv-rollback-test",
                "title": "Should Roll Back",
            },
        )
        with pytest.raises(RuntimeError, match="forced rollback"):
            with db.session_scope() as session:
                session.execute(insert(ConversationRow.__table__).values(**conv_values))
                session.flush()
                raise RuntimeError("forced rollback")

        with db.session_scope() as session:
            remaining = session.execute(
                text("SELECT COUNT(*) FROM conversations WHERE id = 'conv-rollback-test'")
            ).scalar_one()
            assert int(remaining) == 0
    finally:
        await db.stop()

    # 4. Verify Alembic downgrade -1 (0003 -> 0002) -> 0001 -> base -> head cycle cleanly.
    alembic_cfg = AlembicConfig()
    alembic_cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    db_url = f"sqlite:///{db_path.as_posix()}"
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    all_tables = {
        "conversations",
        "messages",
        "audit_records",
        "knowledge_documents",
        "knowledge_chunks",
        "memory_items",
        "workflow_runs",
        "proactive_tasks",
        "proactive_runs",
        "proactive_rules",
        "proactive_notifications",
        "integration_connections",
        "integration_audit_entries",
    }
    engine = create_engine(db_url, future=True)
    try:
        with engine.begin() as conn:
            alembic_cfg.attributes["connection"] = conn
            assert all_tables.issubset(set(inspect(conn).get_table_names()))
            command.downgrade(alembic_cfg, "-1")
            tables_after_0007 = set(inspect(conn).get_table_names())
            assert "integration_connections" not in tables_after_0007
            assert "integration_audit_entries" not in tables_after_0007
            command.downgrade(alembic_cfg, "-1")
            tables_after_0006 = set(inspect(conn).get_table_names())
            assert "proactive_tasks" not in tables_after_0006
            assert "proactive_notifications" not in tables_after_0006
            command.downgrade(alembic_cfg, "-1")
            tables_after_0005 = set(inspect(conn).get_table_names())
            assert "workflow_runs" not in tables_after_0005
            command.downgrade(alembic_cfg, "-1")
            tables_after_0004 = set(inspect(conn).get_table_names())
            assert "memory_items" not in tables_after_0004
            command.downgrade(alembic_cfg, "-1")
            tables_after_step = set(inspect(conn).get_table_names())
            assert "knowledge_documents" not in tables_after_step
            assert "knowledge_chunks" not in tables_after_step
            assert {"conversations", "messages", "audit_records"}.issubset(tables_after_step)

            command.downgrade(alembic_cfg, "0001_initial_conversations")
            tables_after_0001 = set(inspect(conn).get_table_names())
            assert "audit_records" not in tables_after_0001
            assert {"conversations", "messages"}.issubset(tables_after_0001)

            command.downgrade(alembic_cfg, "base")
            tables_after_base = set(inspect(conn).get_table_names())
            assert not (all_tables & tables_after_base)

            command.upgrade(alembic_cfg, "head")
            tables_reupgraded = set(inspect(conn).get_table_names())
            assert all_tables.issubset(tables_reupgraded)
    finally:
        engine.dispose()

    # 5. Confirm raw SQLite integrity_check passes with zero corruption.
    raw_conn = sqlite3.connect(str(db_path))
    try:
        integrity = raw_conn.execute("PRAGMA integrity_check").fetchone()
        assert integrity == ("ok",)
    finally:
        raw_conn.close()
