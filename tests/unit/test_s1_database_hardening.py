"""Section 1.3 stabilization regression tests for SQLite, WAL, and Alembic migrations."""

from __future__ import annotations

import concurrent.futures
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import text

from aura.storage.database import ALEMBIC_DIR, DatabaseConfig, DatabaseManager


@pytest.mark.asyncio
async def test_fresh_db_migrates_to_head_with_wal_and_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.db"
    dm = DatabaseManager(DatabaseConfig(db_path=db_path))
    await dm.start()
    try:
        with dm.session_scope() as sess:
            assert sess.execute(text("PRAGMA journal_mode")).scalar_one() == "wal"
            assert sess.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert sess.execute(text("PRAGMA synchronous")).scalar_one() == 1
            assert sess.execute(text("PRAGMA busy_timeout")).scalar_one() == 5000
            versions = [
                row[0]
                for row in sess.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            ]
            assert versions == ["0007_external_integrations"]
            assert sess.execute(text("PRAGMA integrity_check")).scalar_one() == "ok"
    finally:
        await dm.stop()

    assert dm.is_stopped is True
    assert db_path.is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("dirname", ["dir%20test", "dir#1", "AURA (Test Dir)"])
async def test_database_manager_handles_special_chars_in_path(
    tmp_path: Path,
    dirname: str,
) -> None:
    db_path = tmp_path / dirname / "aura.db"
    dm = DatabaseManager(DatabaseConfig(db_path=db_path))
    await dm.start()
    try:
        with dm.session_scope() as sess:
            assert sess.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        await dm.stop()

    assert db_path.is_file()


@pytest.mark.asyncio
async def test_database_manager_upgrades_legacy_0001_schema_preserving_data(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_0001.db"
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR).replace("%", "%%"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}".replace("%", "%%"))
    command.upgrade(cfg, "0001_initial_conversations")

    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "INSERT INTO conversations "
            "(id, title, status, summary_through_sequence, created_at, updated_at) "
            "VALUES (?, ?, 'active', 0, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            ("conv-legacy-0001", "Legacy Conversation"),
        )
        con.commit()
    finally:
        con.close()

    dm = DatabaseManager(DatabaseConfig(db_path=db_path))
    await dm.start()
    try:
        with dm.session_scope() as sess:
            ver = sess.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            title = sess.execute(
                text("SELECT title FROM conversations WHERE id = :cid"),
                {"cid": "conv-legacy-0001"},
            ).scalar_one()
            integrity = sess.execute(text("PRAGMA integrity_check")).scalar_one()
            assert ver == "0007_external_integrations"
            assert title == "Legacy Conversation"
            assert integrity == "ok"
    finally:
        await dm.stop()


@pytest.mark.asyncio
async def test_sqlite_wal_concurrent_read_write_stress(tmp_path: Path) -> None:
    db_path = tmp_path / "wal_concurrent.db"
    dm = DatabaseManager(DatabaseConfig(db_path=db_path))
    await dm.start()
    try:

        def _worker(tid: int) -> int:
            for idx in range(15):
                with dm.session_scope() as sess:
                    sess.execute(
                        text(
                            "INSERT INTO conversations "
                            "(id, title, status, summary_through_sequence, created_at, updated_at) "
                            "VALUES (:id, :title, 'active', 0, '2026-12-29T00:00:00+00:00', "
                            "'2026-12-29T00:00:00+00:00')"
                        ),
                        {"id": f"w{tid}-{idx}", "title": f"Worker {tid} Row {idx}"},
                    )
                with dm.session_scope() as sess:
                    sess.execute(text("SELECT count(*) FROM conversations")).scalar_one()
            return 15

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            counts = [fut.result() for fut in [pool.submit(_worker, t) for t in range(6)]]

        assert sum(counts) == 90
        with dm.session_scope() as sess:
            assert sess.execute(text("SELECT count(*) FROM conversations")).scalar_one() == 90
            assert sess.execute(text("PRAGMA integrity_check")).scalar_one() == "ok"
    finally:
        await dm.stop()
