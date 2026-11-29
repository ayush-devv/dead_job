"""The durable :class:`~snoozehire.notify.log.NotificationLog` on the core
``notifications`` table (E6, ADR-0008, TM2, PV3).

The console's Needs attention alerts and the dispatcher's per-channel dedupe and daily
cap read these rows, so an alert, its dismissal and "already sent on WhatsApp" all
survive a restart. Records can name other people (a recruiter's DM), so they are
pruned with the other third-party data (:mod:`snoozehire.store.retention`).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import func, select

from snoozehire.contracts._base import MemberId
from snoozehire.store.db import Database
from snoozehire.store.models import NotificationRow

from .log import NotificationRecord

__all__ = ["SqlNotificationLog"]


def _record(row: NotificationRow) -> NotificationRecord | None:
    try:
        record = NotificationRecord.model_validate(row.data)
    except ValidationError:
        return None
    return record.model_copy(update={"dismissed": row.dismissed})


class SqlNotificationLog:
    """A :class:`~snoozehire.notify.log.NotificationLog` in SQL (durable, member-scoped)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def new_id(self) -> str:
        """Return a fresh record ID."""
        return f"ntf-{uuid.uuid4().hex}"

    async def append(self, record: NotificationRecord) -> None:
        """Store ``record``."""
        async with self._db.transaction() as session:
            session.add(
                NotificationRow(
                    id=record.id,
                    member_id=record.member_id,
                    channel=record.channel,
                    delivered=record.delivered,
                    dismissed=record.dismissed,
                    dedupe_key=record.notification.dedupe_key,
                    at=record.at,
                    data=record.model_dump(mode="json"),
                )
            )

    async def was_delivered(self, member_id: MemberId, channel: str, dedupe_key: str) -> bool:
        """True when ``dedupe_key`` already reached ``channel`` for the member."""
        stmt = (
            select(NotificationRow.id)
            .where(
                NotificationRow.member_id == member_id,
                NotificationRow.channel == channel,
                NotificationRow.dedupe_key == dedupe_key,
                NotificationRow.delivered.is_(True),
            )
            .limit(1)
        )
        async with self._db.session() as session:
            return (await session.execute(stmt)).first() is not None

    async def delivered_count_since(
        self, member_id: MemberId, channel: str, since: datetime
    ) -> int:
        """Count delivered records of the member on ``channel`` at or after ``since``."""
        stmt = select(func.count(NotificationRow.id)).where(
            NotificationRow.member_id == member_id,
            NotificationRow.channel == channel,
            NotificationRow.delivered.is_(True),
            NotificationRow.at >= since,
        )
        async with self._db.session() as session:
            return int((await session.execute(stmt)).scalar_one())

    async def recent(
        self, member_id: MemberId, *, channel: str | None = None, limit: int = 50
    ) -> list[NotificationRecord]:
        """Newest first, member-scoped, dismissed records hidden."""
        stmt = select(NotificationRow).where(
            NotificationRow.member_id == member_id, NotificationRow.dismissed.is_(False)
        )
        if channel is not None:
            stmt = stmt.where(NotificationRow.channel == channel)
        stmt = stmt.order_by(NotificationRow.at.desc()).limit(max(1, min(limit, 1000)))
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [r for r in (_record(row) for row in rows) if r is not None]

    async def dismiss(self, member_id: MemberId, record_id: str) -> bool:
        """Hide one of the member's records from the console."""
        async with self._db.transaction() as session:
            stmt = select(NotificationRow).where(
                NotificationRow.member_id == member_id, NotificationRow.id == record_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return False
            row.dismissed = True
        return True
