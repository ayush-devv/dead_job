"""Database engine, sessions and the per-member write lock (ADR-0009, R1, TM2).

SQLite is the default everywhere (one file in WAL mode, shared with DBOS); Postgres is
supported through the same SQLAlchemy URL. Writes that check-then-act (policy
authorisation, posting upserts) start with :func:`lock_member`, so they are serialised
per member on both databases.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from sqlalchemy import Table, event, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import URL, CursorResult, Result, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.sql.dml import Insert

from .models import Base, MemberLockRow

__all__ = [
    "Database",
    "async_url",
    "insert_ignore",
    "lock_member",
    "rowcount",
    "sqlite_url_for",
    "sync_url",
]

_ASYNC_DRIVERS = {"sqlite": "sqlite+aiosqlite", "postgresql": "postgresql+asyncpg"}
_SYNC_DRIVERS = {"sqlite": "sqlite", "postgresql": "postgresql"}
SQLITE_BUSY_TIMEOUT_MS = 30_000


def sqlite_url_for(path: Path) -> str:
    """Return the async SQLAlchemy URL of a SQLite file (POSIX path, so Windows works)."""
    return f"sqlite+aiosqlite:///{path.expanduser().resolve().as_posix()}"


def async_url(url: str) -> str:
    """Return ``url`` with an async driver (``sqlite`` -> ``sqlite+aiosqlite``)."""
    parsed = make_url(url)
    backend = parsed.get_backend_name()
    if parsed.get_driver_name() in {"aiosqlite", "asyncpg", "psycopg", "psycopg_async"}:
        return parsed.render_as_string(hide_password=False)
    driver = _ASYNC_DRIVERS.get(backend)
    if driver is None:
        msg = f"unsupported database backend {backend!r}; use SQLite or Postgres (ADR-0009)"
        raise ValueError(msg)
    return parsed.set(drivername=driver).render_as_string(hide_password=False)


def sync_url(url: str) -> str:
    """Return ``url`` with the default sync driver, e.g. for the SQLite backup API."""
    parsed = make_url(url)
    driver = _SYNC_DRIVERS.get(parsed.get_backend_name())
    if driver is None:
        msg = f"unsupported database backend {parsed.get_backend_name()!r}"
        raise ValueError(msg)
    return parsed.set(drivername=driver).render_as_string(hide_password=False)


def _sqlite_file(url: URL) -> Path | None:
    database = url.database
    if url.get_backend_name() != "sqlite" or not database or database == ":memory:":
        return None
    if database.startswith("file:"):
        return None
    return Path(database)


def _install_sqlite_pragmas(engine: AsyncEngine, *, wal: bool) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:  # pyright: ignore[reportUnusedFunction]
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            if wal:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


class Database:
    """An async SQLAlchemy engine plus session helpers.

    Use :meth:`session` for reads and :meth:`transaction` for writes (commit on
    success, rollback on any error).
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    @classmethod
    def open(cls, url: str, *, echo: bool = False) -> Database:
        """Create a database handle for ``url`` (sync or async form). SQLite files get
        WAL mode, foreign keys and a busy timeout; their directory is created."""
        parsed = make_url(async_url(url))
        file = _sqlite_file(parsed)
        if file is not None:
            file.parent.mkdir(parents=True, exist_ok=True)
        engine = create_async_engine(parsed, echo=echo)
        if parsed.get_backend_name() == "sqlite":
            _install_sqlite_pragmas(engine, wal=file is not None)
        return cls(engine)

    @classmethod
    def for_sqlite_file(cls, path: Path, *, echo: bool = False) -> Database:
        """Open the SQLite database at ``path``."""
        return cls.open(sqlite_url_for(path), echo=echo)

    @property
    def engine(self) -> AsyncEngine:
        """The underlying async engine."""
        return self._engine

    @property
    def url(self) -> str:
        """The database URL with any password hidden (safe to log)."""
        return self._engine.url.render_as_string(hide_password=True)

    @property
    def dialect(self) -> str:
        """``"sqlite"`` or ``"postgresql"``."""
        return self._engine.dialect.name

    @property
    def sqlite_path(self) -> Path | None:
        """The SQLite file, or None for Postgres or an in-memory database."""
        return _sqlite_file(self._engine.url)

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession]:
        """A session for reads; nothing is committed."""
        async with self._sessions() as session:
            yield session

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[AsyncSession]:
        """A session inside one transaction: committed on success, rolled back on error."""
        async with self._sessions() as session, session.begin():
            yield session

    async def create_all(self) -> None:
        """Create every table directly from the models (tests and throwaway databases;
        real installs use :func:`snoozehire.store.migrations.upgrade`)."""
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def dispose(self) -> None:
        """Close every pooled connection."""
        await self._engine.dispose()


def insert_ignore(
    dialect: str, table: Table, values: Mapping[str, Any], index_elements: list[str]
) -> Insert:
    """``INSERT ... ON CONFLICT DO NOTHING`` for SQLite and Postgres."""
    if dialect == "postgresql":
        return (
            postgresql.insert(table)
            .values(**values)
            .on_conflict_do_nothing(index_elements=index_elements)
        )
    return (
        sqlite.insert(table).values(**values).on_conflict_do_nothing(index_elements=index_elements)
    )


def rowcount(result: Result[Any]) -> int:
    """Rows matched by an UPDATE or DELETE."""
    return cast("CursorResult[Any]", result).rowcount


async def lock_member(session: AsyncSession, member_id: str) -> None:
    """Take the member's write lock inside the current transaction.

    This must be the **first** statement of a check-then-write transaction: a write as
    the first statement makes SQLite take its write lock up front (waiting on the busy
    timeout instead of failing with ``SQLITE_BUSY_SNAPSHOT``), and on Postgres it is a
    row lock held until commit (R1, S1).
    """
    bind = session.get_bind()
    table = cast("Table", MemberLockRow.__table__)
    await session.execute(
        insert_ignore(bind.dialect.name, table, {"member_id": member_id, "seq": 0}, ["member_id"])
    )
    await session.execute(
        update(MemberLockRow)
        .where(MemberLockRow.member_id == member_id)
        .values(seq=MemberLockRow.seq + 1)
    )
