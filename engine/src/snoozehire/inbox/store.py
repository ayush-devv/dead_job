"""Inbox persistence: per-thread read state and the InboxEvent sink (E3, E4, ADR-0009).

ADR-0009 names **InboxEvent** (email and LinkedIn DM, deduplicated by Message-ID or
thread ID) and **ActionItem** as core entities. :class:`InboxStore` is the protocol
this module needs; core's ``snoozehire.store`` provides the durable tables (unique on
``(member_id, external_id)``). :class:`InMemoryInboxStore` serves tests and dry runs.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import AwareDatetime, Field

from snoozehire.contracts._base import ContractModel, utc_now
from snoozehire.contracts.connectors import InboxEvent

__all__ = ["InMemoryInboxStore", "InboxStore", "ThreadState"]


class ThreadState(ContractModel):
    """What the reader last saw in one LinkedIn thread (dedup by thread, E4)."""

    member_id: str
    thread_id: str
    digest: str = Field(description="Digest of the list row (snippet + time) last seen.")
    last_event_id: str | None = None
    checked_at: AwareDatetime = Field(default_factory=utc_now)


@runtime_checkable
class InboxStore(Protocol):
    """Member-scoped thread states and inbox events (TM2)."""

    async def thread_state(self, member_id: str, thread_id: str) -> ThreadState | None:
        """The last seen state of a thread, or None."""
        ...

    async def save_thread_state(self, state: ThreadState) -> None:
        """Insert or replace a thread state."""
        ...

    async def save_event(self, event: InboxEvent) -> bool:
        """Store ``event``; False (and no change) when ``external_id`` already exists."""
        ...

    async def events(self, member_id: str) -> list[InboxEvent]:
        """The member's events, oldest first."""
        ...


class InMemoryInboxStore:
    """An :class:`InboxStore` in dicts (single process, not durable)."""

    def __init__(self) -> None:
        self._states: dict[tuple[str, str], ThreadState] = {}
        self._events: dict[tuple[str, str], InboxEvent] = {}

    async def thread_state(self, member_id: str, thread_id: str) -> ThreadState | None:
        return self._states.get((member_id, thread_id))

    async def save_thread_state(self, state: ThreadState) -> None:
        self._states[(state.member_id, state.thread_id)] = state

    async def save_event(self, event: InboxEvent) -> bool:
        key = (event.member_id, event.external_id)
        if key in self._events:
            return False
        self._events[key] = event
        return True

    async def events(self, member_id: str) -> list[InboxEvent]:
        rows = [e for (owner, _), e in self._events.items() if owner == member_id]
        return sorted(rows, key=lambda e: e.received_at)
