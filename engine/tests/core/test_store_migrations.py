"""Alembic migrations match the models and back up before upgrading (IN4, ADR-0009)."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, inspect, text

from snoozehire.contracts.jobs import JobPosting
from snoozehire.store.db import Database
from snoozehire.store.migrations import (
    ALEMBIC_DIR_ENV,
    VERSION_TABLE,
    alembic_dir,
    current_revision,
    downgrade,
    head_revision,
    upgrade,
)
from snoozehire.store.models import Base
from snoozehire.store.opportunities import SqlOpportunityStore


def _include(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    del obj
    if type_ == "table" and reflected and compare_to is None:
        return name in Base.metadata.tables
    return True


def _diff(connection: Connection) -> list[Any]:
    context = MigrationContext.configure(
        connection,
        opts={"compare_type": True, "include_object": _include, "version_table": VERSION_TABLE},
    )
    return list(compare_metadata(context, Base.metadata))


def _tables(connection: Connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def test_migration_scripts_are_found() -> None:
    assert (alembic_dir() / "env.py").is_file()
    assert head_revision() == "0003"


async def test_upgrade_matches_the_models_exactly(sqlite_path: Path) -> None:
    db = Database.for_sqlite_file(sqlite_path)
    try:
        result = await upgrade(db)
        assert result.before is None
        assert result.after == head_revision()
        assert result.backup is None  # nothing to back up in a new database
        async with db.engine.connect() as conn:
            assert await conn.run_sync(_diff) == []
            tables = await conn.run_sync(_tables)
        assert set(Base.metadata.tables) <= tables
        assert VERSION_TABLE in tables
    finally:
        await db.dispose()


async def test_second_upgrade_is_a_no_op(sqlite_path: Path) -> None:
    db = Database.for_sqlite_file(sqlite_path)
    try:
        await upgrade(db)
        again = await upgrade(db)
        assert again.before == again.after == head_revision()
        assert again.backup is None
    finally:
        await db.dispose()


async def test_downgrade_to_base_keeps_foreign_tables(sqlite_path: Path) -> None:
    """DBOS shares the file (ADR-0009): our migrations never touch its tables."""
    db = Database.for_sqlite_file(sqlite_path)
    try:
        async with db.engine.begin() as conn:
            await conn.execute(text("CREATE TABLE dbos_workflow_status (id TEXT PRIMARY KEY)"))
        await upgrade(db)
        assert await downgrade(db, "base") is None
        async with db.engine.connect() as conn:
            tables = await conn.run_sync(_tables)
        assert "dbos_workflow_status" in tables
        assert not (set(Base.metadata.tables) & tables)
        assert await current_revision(db) is None
    finally:
        await db.dispose()


_NEXT_REVISION = '''"""a future release adds a column"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("opportunities") as batch:
        batch.add_column(sa.Column("future_note", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("opportunities") as batch:
        batch.drop_column("future_note")
'''


async def test_upgrade_backs_up_and_keeps_existing_data(
    sqlite_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    member_id: str,
    sample_posting: JobPosting,
) -> None:
    """IN4: a release with a new revision backs the database up, then migrates it
    without losing data."""
    scripts = tmp_path / "alembic"
    shutil.copytree(alembic_dir(), scripts, ignore=shutil.ignore_patterns("__pycache__"))
    (scripts / "versions" / "0004_future.py").write_text(_NEXT_REVISION, encoding="utf-8")
    monkeypatch.setenv(ALEMBIC_DIR_ENV, str(scripts))
    backups = tmp_path / "backups"
    db = Database.for_sqlite_file(sqlite_path)
    try:
        await upgrade(db, revision="0003")
        opp = (await SqlOpportunityStore(db).upsert_posting(member_id, sample_posting)).opportunity
        result = await upgrade(db, backup_dir=backups)
        assert (result.before, result.after) == ("0003", "0004")
        assert await SqlOpportunityStore(db).get(member_id, opp.id) is not None
    finally:
        await db.dispose()
    assert result.backup is not None
    assert result.backup.parent == backups
    assert "0003" in result.backup.name
    with closing(sqlite3.connect(result.backup)) as conn:
        (count,) = conn.execute("SELECT count(*) FROM opportunities").fetchone()
        columns = {row[1] for row in conn.execute("PRAGMA table_info(opportunities)")}
    assert count == 1
    assert "future_note" not in columns  # the backup is the pre-migration state
