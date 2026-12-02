"""What the engine is doing right now, for the console's live view (in memory only).

The job workflow publishes each stage it starts and ends (``plan``, ``posting_check``,
``jd_extract``, ``ats_round_2``, ``apply``, ...), and a gated session publishes each
browser action it takes (``goto``, ``type``, ``select``, ``upload``, ``fill_otp``,
``submit_application``, ...). Two kinds come from outside a job's run: ``mail`` (the
mail monitor stored a new message; ``name`` is its category only, never its subject or
sender) and ``found`` (discovery stored a new job). The console's ``/live`` page reads
them back.

Only fixed names from the engine's own code are kept, with the host of the page (never
its path), the action's outcome and a résumé round's ATS score. Never a value typed,
a field label, page text or a model's words: nothing here can leak a secret or carry
a prompt injection. Publishing never raises and never waits, so a full or failing
board can never slow or break an application. The board forgets everything on a
restart; the job states in the store remain the record.
"""

from __future__ import annotations

import itertools
import logging
import secrets
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from snoozehire.contracts._base import utc_now

__all__ = ["AMBIENT_KINDS", "LiveBoard", "LiveEvent", "LivePublisher"]

_log = logging.getLogger(__name__)

_MAX_EVENTS = 400
"""Events kept per member (the newest)."""
_MAX_NAME = 60
_MAX_HOST = 120
_ACTIVE_FOR = timedelta(minutes=15)
"""A job with no event for this long is no longer shown as being worked on."""
AMBIENT_KINDS = frozenset({"mail", "found"})
"""Events from outside a job's run: they never make a job the one being worked on."""


class LivePublisher(Protocol):
    """One job's browser-session publisher (see :meth:`LiveBoard.for_job`)."""

    def __call__(self, name: str, status: str, host: str = "") -> None:
        """Record a browser action ``name`` with its outcome and the page's host."""
        ...


@dataclass(frozen=True, slots=True)
class LiveEvent:
    """One thing the engine did. ``kind`` is ``stage`` (a workflow step), ``action`` (a
    browser action) or ``done`` (the job's run ended, ``status`` is its outcome)."""

    seq: int
    at: datetime
    opportunity_id: str
    kind: str
    """``stage``, ``action``, ``done``, or (outside a run) ``mail`` and ``found``."""
    name: str
    status: str
    host: str = ""
    score: float | None = None


def _clip(value: str, limit: int) -> str:
    return "".join(c for c in value[:limit] if c.isprintable())


class LiveBoard:
    """The newest engine events per member (see the module docstring)."""

    def __init__(self, *, clock: Callable[[], datetime] = utc_now, size: int = _MAX_EVENTS) -> None:
        self._clock = clock
        self._size = size
        self._events: dict[str, deque[LiveEvent]] = {}
        self._seq = itertools.count(1)
        self.epoch = secrets.token_hex(4)
        """Changes with every board (an engine restart): a page that saw another epoch
        starts again from the first event, since sequence numbers restart too."""

    def publish(
        self,
        member_id: str,
        opportunity_id: str,
        kind: str,
        name: str,
        status: str,
        *,
        host: str = "",
        score: float | None = None,
    ) -> None:
        """Record one event; never raises."""
        try:
            event = LiveEvent(
                seq=next(self._seq),
                at=self._clock(),
                opportunity_id=_clip(opportunity_id, 80),
                kind=_clip(kind, 10),
                name=_clip(name, _MAX_NAME),
                status=_clip(status, 30),
                host=_clip(host.lower(), _MAX_HOST),
                score=float(score) if isinstance(score, int | float) else None,
            )
            events = self._events.get(member_id)
            if events is None:
                events = self._events[member_id] = deque(maxlen=self._size)
            events.append(event)
        except Exception:  # the live view must never break an application
            _log.debug("live event dropped", exc_info=True)

    def for_job(self, member_id: str, opportunity_id: str) -> LivePublisher:
        """A browser session's publisher: ``publish(action, outcome)`` with the host the
        session adds itself."""

        def publish(name: str, status: str, host: str = "") -> None:
            self.publish(member_id, opportunity_id, "action", name, status, host=host)

        return publish

    def events(self, member_id: str, *, after: int = 0) -> Sequence[LiveEvent]:
        """The member's events newer than sequence number ``after``, oldest first."""
        return [e for e in self._events.get(member_id, ()) if e.seq > after]

    def active(self, member_id: str) -> str | None:
        """The job being worked on now: the newest event's job, unless that job's run
        ended or went quiet."""
        events = self._events.get(member_id)
        last = next((e for e in reversed(events or ()) if e.kind not in AMBIENT_KINDS), None)
        if last is None or last.kind == "done" or self._clock() - last.at > _ACTIVE_FOR:
            return None
        return last.opportunity_id
