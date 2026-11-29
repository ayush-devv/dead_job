"""Schema migrations and backups (IN4, ADR-0009).

Upgrades never lose user data: before an existing SQLite database is migrated, an
online backup (the SQLite backup API, safe while other processes use the file) is
written next to it. Migrations live in ``engine/alembic`` and are run from code, so a
laptop install needs no ``alembic.ini``.

Alembic's version table is ``snoozehire_alembic_version`` because DBOS shares the
database file (ADR-0009); tables that are not ours are ignored by autogenerate.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect

from alembic import command
from snoozehire.contracts._base import utc_now

from .db import Database
from .models import Base

__all__ = [
    "ALEMBIC_DIR_ENV",
    "VERSION_TABLE",
    "MigrationResult",
    "alembic_config",
    "alembic_dir",
    "backup_sqlite",
    "current_revision",
    "downgrade",
    "head_revision",
    "upgrade",
]

ALEMBIC_DIR_ENV = "SNOOZEHIRE_ALEMBIC_DIR"
VERSION_TABLE = "snoozehire_alembic_version"


def alembic_dir() -> Path:
    """Locate the migration scripts: ``$SNOOZEHIRE_ALEMBIC_DIR``, a copy packaged as
    ``snoozehire/store/_alembic``, or ``engine/alembic`` in a source checkout."""
    override = os.environ.get(ALEMBIC_DIR_ENV)
    candidates = [Path(override)] if override else []
    here = Path(__file__).resolve().parent
    candidates += [here / "_alembic", here.parents[2] / "alembic"]
    for candidate in candidates:
        if (candidate / "env.py").is_file():
            return candidate
    msg = f"migration scripts not found (looked in {[str(c) for c in candidates]})"
    raise FileNotFoundError(msg)


def alembic_config() -> Config:
    """An Alembic config pointing at :func:`alembic_dir` (no ini file needed)."""
    config = Config()
    config.set_main_option("script_location", str(alembic_dir()))
    config.set_main_option("version_table", VERSION_TABLE)
    return config


def head_revision() -> str:
    """The newest migration revision shipped with this engine."""
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    if head is None:
        msg = "no migration revisions found"
        raise RuntimeError(msg)
    return head


def _current(connection: Connection) -> str | None:
    context = MigrationContext.configure(connection, opts={"version_table": VERSION_TABLE})
    return context.get_current_revision()


def _has_app_tables(connection: Connection) -> bool:
    existing = set(inspect(connection).get_table_names())
    return bool(existing & set(Base.metadata.tables))


async def current_revision(db: Database) -> str | None:
    """The database's current revision, or None before the first migration."""
    async with db.engine.connect() as conn:
        return await conn.run_sync(_current)


def backup_sqlite(source: Path, destination: Path) -> Path:
    """Copy the SQLite database ``source`` to ``destination`` with the online backup API."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
    return destination


def _backup_name(db_path: Path, revision: str | None, now: datetime) -> str:
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    return f"{db_path.stem}-{revision or 'unversioned'}-{stamp}.db"


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """What :func:`upgrade` did."""

    before: str | None
    after: str | None
    backup: Path | None


def _run(connection: Connection, action: str, revision: str) -> None:
    config = alembic_config()
    config.attributes["connection"] = connection
    if action == "upgrade":
        command.upgrade(config, revision)
    else:
        command.downgrade(config, revision)


async def upgrade(
    db: Database, *, revision: str = "head", backup_dir: Path | None = None
) -> MigrationResult:
    """Migrate ``db`` to ``revision``. An existing SQLite database that is not yet at
    the target is backed up first, into ``backup_dir`` (default: ``backups/`` next to
    the database file) (IN4)."""
    target = head_revision() if revision == "head" else revision
    async with db.engine.connect() as conn:
        before = await conn.run_sync(_current)
        has_data = await conn.run_sync(_has_app_tables)
    backup: Path | None = None
    path = db.sqlite_path
    if before != target and has_data and path is not None and path.exists():
        folder = backup_dir or path.parent / "backups"
        backup = await asyncio.to_thread(
            backup_sqlite, path, folder / _backup_name(path, before, utc_now())
        )
    async with db.engine.begin() as conn:
        await conn.run_sync(_run, "upgrade", revision)
    return MigrationResult(before=before, after=await current_revision(db), backup=backup)


async def downgrade(db: Database, revision: str) -> str | None:
    """Downgrade ``db`` to ``revision`` (``"base"`` removes every table). Returns the
    new revision."""
    async with db.engine.begin() as conn:
        await conn.run_sync(_run, "downgrade", revision)
    return await current_revision(db)
