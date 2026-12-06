"""Per-opportunity attempt records: the apply-started marker (R1, BF2, H3) and the
retry state of transient failures (BF9).

**Apply marker.** The ``apply`` step writes ``apply_started_at`` durably *before* it
opens the browser, and the ``record`` or ``park`` step clears it once the outcome is
stored. Steps are at-least-once: after a crash a durable runner replays the finished
steps and runs ``apply`` again. Finding the marker still set means an earlier attempt
may already have pressed a submitting control (a gated Submit before ``complete()``,
or a hidden "Next" before the BF2 backstop recorded it), so the job is parked for a
portal re-check instead of being filled again (BF2: re-check, never retry blindly).
Only when nothing can have gone out is it applied again instead: no submit key
(a gated Submit reserves it durably before the press) and ``page_call`` ``idle`` (no
page action was in flight when the attempt stopped; see :attr:`AttemptRecord.page_call`).

**Retries (BF9).** A retriable failure counts one more ``failures`` and sets
``next_attempt_at`` with exponential backoff; the due-job selection skips the job
until then. After :attr:`RetryPolicy.max_attempts` failures the job is parked with
the last error, and the count starts again when the member resumes it.

Layout: ``<data_root>/<member>/attempts/<opportunity>.json``, written atomically
(temp file, fsync, rename), so a crash never leaves half a record.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from snoozehire.contracts._base import MemberId, OpportunityId

from .provenance import safe_path_part

__all__ = ["AttemptLedger", "AttemptRecord", "FileAttemptLedger", "RetryPolicy"]


class AttemptRecord(BaseModel):
    """What the engine remembers about one opportunity's runs between workflows."""

    model_config = ConfigDict(extra="forbid")

    member_id: MemberId
    opportunity_id: OpportunityId
    apply_started_at: AwareDatetime | None = None
    """Set before the browser opens; cleared once the apply outcome is recorded."""
    page_call: Literal["idle", "busy"] | None = None
    """Written by the apply executor's session wrapper (``RecordingSession``) around
    every call that can change the page: ``busy`` (durably) before it, ``idle`` once it
    returned or raised an engine error. None: nothing recorded this attempt."""
    failures: int = Field(default=0, ge=0)
    """Retriable failures in a row (BF9)."""
    next_attempt_at: AwareDatetime | None = None
    """Not selected for a scheduled run before this time (BF9 backoff)."""
    last_error: str = Field(default="", max_length=500)

    def due(self, now: datetime) -> bool:
        """True when the backoff (if any) has passed."""
        return self.next_attempt_at is None or self.next_attempt_at <= now


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Backoff for retriable failures (BF9): ``base * 2**(n-1)``, at most ``cap``; the
    job is parked after ``max_attempts`` failures in a row."""

    base: timedelta = timedelta(hours=1)
    cap: timedelta = timedelta(hours=24)
    max_attempts: int = 4

    def delay(self, failures: int) -> timedelta:
        """The wait after the ``failures``-th failure in a row (1-based)."""
        exponent = min(max(failures - 1, 0), 16)
        return min(self.base * (2**exponent), self.cap)


@runtime_checkable
class AttemptLedger(Protocol):
    """Durable per-opportunity attempt records (spine-owned)."""

    async def get(self, member_id: MemberId, opportunity_id: OpportunityId) -> AttemptRecord:
        """The record (an empty one when none is stored)."""
        ...

    async def save(self, record: AttemptRecord) -> None:
        """Store ``record`` durably before returning."""
        ...


def _write_durable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class FileAttemptLedger:
    """An :class:`AttemptLedger` on the member's volume (ADR-0009 §4)."""

    def __init__(self, data_root: Path) -> None:
        self._root = data_root

    def _path(self, member_id: MemberId, opportunity_id: OpportunityId) -> Path:
        member = safe_path_part(member_id)
        return self._root / member / "attempts" / f"{safe_path_part(opportunity_id)}.json"

    async def get(self, member_id: MemberId, opportunity_id: OpportunityId) -> AttemptRecord:
        """See :class:`AttemptLedger`."""
        return await asyncio.to_thread(self._get, member_id, opportunity_id)

    def _get(self, member_id: MemberId, opportunity_id: OpportunityId) -> AttemptRecord:
        path = self._path(member_id, opportunity_id)
        if not path.is_file():
            return AttemptRecord(member_id=member_id, opportunity_id=opportunity_id)
        record = AttemptRecord.model_validate_json(path.read_text(encoding="utf-8"))
        if record.member_id != member_id or record.opportunity_id != opportunity_id:
            msg = f"attempt record {path.name} belongs to another job"
            raise ValueError(msg)
        return record

    async def save(self, record: AttemptRecord) -> None:
        """See :class:`AttemptLedger`."""
        path = self._path(record.member_id, record.opportunity_id)
        await asyncio.to_thread(_write_durable, path, record.model_dump_json(indent=2))
