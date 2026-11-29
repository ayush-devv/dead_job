"""Alembic environment for the SnoozeHire store (IN4, ADR-0009).

Run from code by :mod:`snoozehire.store.migrations` (which passes a connection), or by
hand for new revisions::

    uv run alembic -c engine/alembic/alembic.ini -x url=sqlite:///dev.db \
        revision --autogenerate -m "describe the change"

Only tables defined in :mod:`snoozehire.store.models` are managed; DBOS and any other
tables in the same database are ignored.
"""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import Connection, create_engine, pool

from snoozehire.store.db import sync_url
from snoozehire.store.migrations import VERSION_TABLE
from snoozehire.store.models import Base

config = context.config
target_metadata = Base.metadata


def _include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object | None
) -> bool:
    del obj
    if type_ == "table" and reflected and compare_to is None:
        return name in target_metadata.tables
    return True


def _url() -> str:
    url = context.get_x_argument(as_dictionary=True).get("url")
    url = (
        url or os.environ.get("SNOOZEHIRE_DATABASE_URL") or config.get_main_option("sqlalchemy.url")
    )
    if not url:
        msg = "pass -x url=<database url> or set SNOOZEHIRE_DATABASE_URL"
        raise RuntimeError(msg)
    return sync_url(url)


def _run_with(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        include_object=_include_object,
        compare_type=True,
        version_table=VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of running it."""
    context.configure(
        url=_url(),
        literal_binds=True,
        target_metadata=target_metadata,
        render_as_batch=True,
        include_object=_include_object,
        version_table=VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run against a connection handed over by the engine, or a fresh sync engine."""
    connection = config.attributes.get("connection")
    if isinstance(connection, Connection):
        _run_with(connection)
        return
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as conn:
        _run_with(conn)
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
