"""The notification log: the always-on console channel and per-channel dedupe (E6, ADR-0008).

Every notification is recorded here first. The console's "Needs attention" view reads it,
so a member sees every alert even with no WhatsApp and no email configured (ADR-0008:
"always on"). The dispatcher also uses it to send a ``dedupe_key`` once per channel and
to enforce the per-channel daily cap.

The in-memory implementation is for tests and the laptop demo; the integrator backs the
:class:`NotificationLog` protocol with the store (contract change request).
"""

from __future__ import annotations

import itertools
from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import AwareDatetime, Field

from snoozehire.contracts._base import ContractModel, Identifier, MemberId, utc_now
from snoozehire.contracts.connectors import Notification

__all__ = [
    "CONSOLE_CHANNEL",
    "InMemoryNotificationLog",
    "NotificationLog",
    "NotificationRecord",
]

CONSOLE_CHANNEL = "console"
"""Name of the always-on channel: the console's Needs attention view (ADR-0008)."""


class NotificationRecord(ContractModel):
    """One notification on one channel, with its delivery outcome (E6)."""

    id: Identifier
    member_id: MemberId
    channel: str = Field(min_length=1, max_length=64)
    notification: Notification
    delivered: bool
    detail: str = ""
    at: AwareDatetime = Field(default_factory=utc_now)
    dismissed: bool = False


@runtime_checkable
class NotificationLog(Protocol):
    """Member-scoped, append-only record of notifications (E6, TM2)."""

    async def append(self, record: NotificationRecord) -> None:
        """Store ``record``."""
        ...

    async def was_delivered(self, member_id: MemberId, channel: str, dedupe_key: str) -> bool:
        """True when a notification with ``dedupe_key`` already reached ``channel``."""
        ...

    async def delivered_count_since(
        self, member_id: MemberId, channel: str, since: datetime
    ) -> int:
        """How many notifications reached ``channel`` for the member since ``since``."""
        ...

    async def recent(
        self, member_id: MemberId, *, channel: str | None = None, limit: int = 50
    ) -> list[NotificationRecord]:
        """The member's newest records first, without dismissed ones."""
        ...

    async def dismiss(self, member_id: MemberId, record_id: str) -> bool:
        """Hide one of the member's records from the console; False when not found."""
        ...

    def new_id(self) -> str:
        """Return a fresh record ID."""
        ...


class InMemoryNotificationLog:
    """A :class:`NotificationLog` held in a list (tests and the laptop demo)."""

    def __init__(self) -> None:
        self._records: list[NotificationRecord] = []
        self._ids = itertools.count(1)

    def new_id(self) -> str:
        """Return a fresh record ID."""
        return f"ntf-{next(self._ids)}"

    async def append(self, record: NotificationRecord) -> None:
        """Store ``record``."""
        self._records.append(record)

    async def was_delivered(self, member_id: MemberId, channel: str, dedupe_key: str) -> bool:
        """True when ``dedupe_key`` already reached ``channel`` for the member."""
        return any(
            r.member_id == member_id
            and r.channel == channel
            and r.delivered
            and r.notification.dedupe_key == dedupe_key
            for r in self._records
        )

    async def delivered_count_since(
        self, member_id: MemberId, channel: str, since: datetime
    ) -> int:
        """Count delivered records of the member on ``channel`` at or after ``since``."""
        return sum(
            1
            for r in self._records
            if r.member_id == member_id and r.channel == channel and r.delivered and r.at >= since
        )

    async def recent(
        self, member_id: MemberId, *, channel: str | None = None, limit: int = 50
    ) -> list[NotificationRecord]:
        """Newest first, member-scoped, dismissed records hidden."""
        rows = [
            r
            for r in self._records
            if r.member_id == member_id
            and not r.dismissed
            and (channel is None or r.channel == channel)
        ]
        rows.sort(key=lambda r: r.at, reverse=True)
        return rows[:limit]

    async def dismiss(self, member_id: MemberId, record_id: str) -> bool:
        """Mark one of the member's records dismissed."""
        for index, record in enumerate(self._records):
            if record.id == record_id and record.member_id == member_id:
                self._records[index] = record.model_copy(update={"dismissed": True})
                return True
        return False
