"""Per-member export and deletion of database rows (PV4, TM2, ADR-0009 section 4).

Every table carries ``member_id``, so one generic pass covers them all. Encrypted
secrets and wrapped data keys are never exported (SEC1): the export lists secret
names only. Files in the member's directory are handled by the caller.
"""

from __future__ import annotations

import base64
from datetime import date, datetime
from typing import Any

from sqlalchemy import Table, delete, select

from .db import Database
from .models import Base

__all__ = ["EXCLUDED_FROM_EXPORT", "delete_member_data", "export_member_data", "member_tables"]

EXCLUDED_FROM_EXPORT = frozenset({"secrets", "member_keys", "member_locks"})
"""Tables whose contents never leave the database (ciphertext, keys, locks)."""


def member_tables() -> list[Table]:
    """Every table with a ``member_id`` column, parents before children."""
    return [t for t in Base.metadata.sorted_tables if "member_id" in t.c]


def _plain(value: object) -> object:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    return value


async def export_member_data(db: Database, member_id: str) -> dict[str, list[dict[str, Any]]]:
    """All of ``member_id``'s rows as JSON-ready dicts, keyed by table (PV4)."""
    out: dict[str, list[dict[str, Any]]] = {}
    async with db.session() as session:
        for table in member_tables():
            if table.name in EXCLUDED_FROM_EXPORT:
                continue
            result = await session.execute(select(table).where(table.c.member_id == member_id))
            out[table.name] = [
                {key: _plain(val) for key, val in row.items()} for row in result.mappings()
            ]
        names = await session.execute(
            select(Base.metadata.tables["secrets"].c.name).where(
                Base.metadata.tables["secrets"].c.member_id == member_id
            )
        )
        out["secret_names"] = [{"name": n} for n in names.scalars()]
    return out


async def delete_member_data(db: Database, member_id: str) -> dict[str, int]:
    """Delete every row of ``member_id`` in one transaction; returns rows per table (PV4)."""
    counts: dict[str, int] = {}
    async with db.transaction() as session:
        for table in reversed(member_tables()):
            result = await session.execute(delete(table).where(table.c.member_id == member_id))
            counts[table.name] = int(getattr(result, "rowcount", 0) or 0)
    return counts
