"""The durable :class:`~snoozehire.collector.store.PostStore` on the core
``collector_posts`` table (D4, TM2, PV3, ADR-0009).

One row per member and post ID with the whole :class:`PostRecord` in ``data``, so a
post already decided is never classified again after a restart (D4 dedup, no repeated
model cost). Posts carry other people's names, headlines and addresses, so
:meth:`SqlPostStore.prune` drops the ones not seen since the retention cutoff (PV3).
Every query filters on the calling member (TM2).
"""

from __future__ import annotations

from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import delete, select

from snoozehire.store.db import Database, lock_member, rowcount
from snoozehire.store.models import CollectorPostRow

from .store import PostRecord

__all__ = ["SqlPostStore"]


def _record(row: CollectorPostRow | None) -> PostRecord | None:
    if row is None or not row.data:
        return None
    try:
        return PostRecord.model_validate(row.data)
    except ValidationError:
        return None


class SqlPostStore:
    """A :class:`~snoozehire.collector.store.PostStore` in SQL (durable, member-scoped)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, member_id: str, post_id: str) -> PostRecord | None:
        """Return the logged post, or None."""
        stmt = select(CollectorPostRow).where(
            CollectorPostRow.member_id == member_id, CollectorPostRow.post_id == post_id
        )
        async with self._db.session() as session:
            return _record((await session.execute(stmt)).scalar_one_or_none())

    async def save(self, record: PostRecord) -> PostRecord:
        """Insert or replace the record for ``(member_id, post_id)``."""
        member_id = record.member_id
        async with self._db.transaction() as session:
            await lock_member(session, member_id)
            stmt = select(CollectorPostRow).where(
                CollectorPostRow.member_id == member_id,
                CollectorPostRow.post_id == record.post.post_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                row = CollectorPostRow(member_id=member_id, post_id=record.post.post_id)
                session.add(row)
            row.opportunity_id = record.decision.opportunity_id
            row.last_seen_at = record.last_seen_at
            row.data = record.model_dump(mode="json")
        return record

    async def find_by_opportunity(self, member_id: str, opportunity_id: str) -> PostRecord | None:
        """Return the post that created or fed an opportunity (outreach needs its author)."""
        stmt = (
            select(CollectorPostRow)
            .where(
                CollectorPostRow.member_id == member_id,
                CollectorPostRow.opportunity_id == opportunity_id,
            )
            .order_by(CollectorPostRow.last_seen_at.desc())
            .limit(1)
        )
        async with self._db.session() as session:
            return _record((await session.execute(stmt)).scalar_one_or_none())

    async def list_for_member(self, member_id: str, *, limit: int = 500) -> list[PostRecord]:
        """The member's posts, newest first."""
        stmt = (
            select(CollectorPostRow)
            .where(CollectorPostRow.member_id == member_id)
            .order_by(CollectorPostRow.last_seen_at.desc())
            .limit(max(1, min(limit, 5000)))
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [r for r in (_record(row) for row in rows) if r is not None]

    async def prune(self, member_id: str, before: datetime) -> int:
        """Forget the member's posts not seen since ``before`` (PV3); returns how many."""
        async with self._db.transaction() as session:
            await lock_member(session, member_id)
            result = await session.execute(
                delete(CollectorPostRow)
                .where(
                    CollectorPostRow.member_id == member_id,
                    CollectorPostRow.last_seen_at < before,
                )
                .execution_options(synchronize_session=False)
            )
        return rowcount(result)
