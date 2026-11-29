"""The durable :class:`~snoozehire.inbox.store.InboxStore` on the core tables (E3, E4,
TM2, ADR-0009).

* ``inbox_threads``: what the reader last saw in each LinkedIn thread, so an unchanged
  thread is not reopened after a restart (dedup by thread; every reopen costs LinkedIn
  budget, S1);
* ``inbox_events`` and ``action_items`` (:class:`~snoozehire.store.repositories.InboxRepository`):
  the events themselves, unique per external ID, shared with the job-mail monitor.

Thread states hold only IDs and digests; the events are pruned with the other
third-party data (PV3, :mod:`snoozehire.store.retention`).
"""

from __future__ import annotations

from pydantic import ValidationError
from sqlalchemy import select

from snoozehire.contracts.connectors import InboxEvent
from snoozehire.store.db import Database, lock_member
from snoozehire.store.models import InboxThreadRow
from snoozehire.store.repositories import InboxRepository

from .store import ThreadState

__all__ = ["SqlInboxStore"]


class SqlInboxStore:
    """An :class:`~snoozehire.inbox.store.InboxStore` in SQL (durable, member-scoped)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def thread_state(self, member_id: str, thread_id: str) -> ThreadState | None:
        """The last seen state of a thread, or None."""
        stmt = select(InboxThreadRow).where(
            InboxThreadRow.member_id == member_id, InboxThreadRow.thread_id == thread_id
        )
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None or not row.data:
            return None
        try:
            return ThreadState.model_validate(row.data)
        except ValidationError:
            return None

    async def save_thread_state(self, state: ThreadState) -> None:
        """Insert or replace a thread state."""
        async with self._db.transaction() as session:
            await lock_member(session, state.member_id)
            stmt = select(InboxThreadRow).where(
                InboxThreadRow.member_id == state.member_id,
                InboxThreadRow.thread_id == state.thread_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                row = InboxThreadRow(member_id=state.member_id, thread_id=state.thread_id)
                session.add(row)
            row.digest = state.digest
            row.checked_at = state.checked_at
            row.data = state.model_dump(mode="json")

    async def save_event(self, event: InboxEvent) -> bool:
        """Store ``event``; False (and no change) when ``external_id`` already exists."""
        _, created = await InboxRepository(self._db, event.member_id).add(event)
        return created

    async def events(self, member_id: str) -> list[InboxEvent]:
        """The member's events, oldest first."""
        events = await InboxRepository(self._db, member_id).list(limit=1000)
        return sorted(events, key=lambda e: e.received_at)
