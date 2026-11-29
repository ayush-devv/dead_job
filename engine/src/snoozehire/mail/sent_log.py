"""The connector's sent log: Message-ID -> send state (R1, O4, ADR-0006).

A record is written as ``pending`` *before* the SMTP transaction and becomes ``sent`` or
``failed`` after it. A ``pending`` record that is never resolved (a crash, or a dropped
connection after ``DATA``) means the mail may have gone out, so it is never resent
automatically: the policy layer keeps the idempotency key consumed (``UNCERTAIN``).
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from filelock import FileLock
from pydantic import AwareDatetime, Field, ValidationError

from snoozehire.contracts._base import ContractModel, MemberId, utc_now

__all__ = ["InMemorySentLog", "JsonlSentLog", "SentLog", "SentRecord", "SentState"]


class SentState(StrEnum):
    """State of one outgoing Message-ID."""

    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class SentRecord(ContractModel):
    """One entry of the sent log. No body, no secrets: only what dedup needs."""

    member_id: MemberId
    message_id: str = Field(min_length=3)
    idempotency_key: str
    to: str
    state: SentState
    detail: str = ""
    at: AwareDatetime = Field(default_factory=utc_now)


@runtime_checkable
class SentLog(Protocol):
    """Where the connector remembers what it sent (core may back this with the store)."""

    async def get(self, member_id: MemberId, message_id: str) -> SentRecord | None:
        """The latest record for ``message_id`` of ``member_id``, or None."""
        ...

    async def put(self, record: SentRecord) -> None:
        """Store ``record`` as the latest state of its Message-ID."""
        ...


class InMemorySentLog:
    """A :class:`SentLog` in a dict (tests, dry runs)."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], SentRecord] = {}

    async def get(self, member_id: MemberId, message_id: str) -> SentRecord | None:
        """Return the latest record."""
        return self.records.get((member_id, message_id))

    async def put(self, record: SentRecord) -> None:
        """Store the record."""
        self.records[(record.member_id, record.message_id)] = record


class JsonlSentLog:
    """A :class:`SentLog` in an append-only JSON-lines file in the member's data dir.

    A file lock serialises writers across processes; the last line for a Message-ID wins.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = FileLock(str(path) + ".lock")

    def _read_all(self) -> dict[tuple[str, str], SentRecord]:
        out: dict[tuple[str, str], SentRecord] = {}
        if not self._path.exists():
            return out
        with self._path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = SentRecord.model_validate_json(line)
                except ValidationError:
                    continue  # a torn last line after a crash is ignored
                out[(record.member_id, record.message_id)] = record
        return out

    def _get_sync(self, member_id: str, message_id: str) -> SentRecord | None:
        with self._lock:
            return self._read_all().get((member_id, message_id))

    def _put_sync(self, record: SentRecord) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._path.open("a", encoding="utf-8") as handle:
            handle.write(record.model_dump_json() + "\n")
            handle.flush()

    async def get(self, member_id: MemberId, message_id: str) -> SentRecord | None:
        """Return the latest record."""
        return await asyncio.to_thread(self._get_sync, member_id, message_id)

    async def put(self, record: SentRecord) -> None:
        """Append the record."""
        await asyncio.to_thread(self._put_sync, record)

    def _prune_sync(self, before: datetime) -> int:
        if not self._path.exists():
            return 0
        with self._lock:
            records = self._read_all()
            keep = [r for r in records.values() if r.state is SentState.PENDING or r.at >= before]
            dropped = len(records) - len(keep)
            if not dropped:
                return 0
            partial = self._path.with_name(self._path.name + ".tmp")
            with partial.open("w", encoding="utf-8") as handle:
                handle.writelines(r.model_dump_json() + "\n" for r in keep)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(partial, self._path)
        return dropped

    async def prune(self, before: datetime) -> int:
        """Forget sent and failed records older than ``before``: the ``to`` address is
        someone else's personal data (PV3). A ``pending`` record is kept whatever its
        age (the mail may have gone out). The policy layer's idempotency key, not this
        log, is what refuses a second send (R1). Returns how many records went."""
        return await asyncio.to_thread(self._prune_sync, before)
