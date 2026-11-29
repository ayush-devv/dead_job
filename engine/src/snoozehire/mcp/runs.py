"""Active runs: what a tool handler may reach for the run that called it (TM9, BF2).

When the spine starts a model run that has tools, it opens an :class:`ActiveRun`
keyed by the run's job token. Handlers find it from their :class:`ToolContext` with
:meth:`ActiveRuns.get`; a token for another member or another opportunity can never
reach it. The run carries:

* the :class:`GetJobOutput` the ``get_job`` tool returns (ADR-0007: nothing else);
* the gated :class:`ApplySession` (browser handlers call it, never a raw page);
* a :class:`RunRecord` of what the engine itself observed: ``submit_application``
  outputs, BF2 backstop hits from ``act``, parks the gated session raised itself
  (CAPTCHA, bot wall, stuck; BF5, BF6) and ``park_job`` requests. The spine decides the
  run's outcome from this record, never from what the model says it did.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from snoozehire.contracts.adapters import ApplySession
from snoozehire.contracts.errors import ToolAuthError
from snoozehire.contracts.jobs import ParkInfo
from snoozehire.contracts.tools import (
    ActOutput,
    GetJobOutput,
    JobTokenClaims,
    ParkJobInput,
    SubmitApplicationOutput,
    ToolContext,
)

__all__ = ["ActiveRun", "ActiveRuns", "RunRecord"]


@dataclass(slots=True)
class RunRecord:
    """Engine-observed facts of one run (the source of truth for its outcome)."""

    submits: list[SubmitApplicationOutput] = field(default_factory=list[SubmitApplicationOutput])
    unplanned: list[ActOutput] = field(default_factory=list[ActOutput])
    parks: list[ParkJobInput] = field(default_factory=list[ParkJobInput])
    engine_parks: list[ParkInfo] = field(default_factory=list[ParkInfo])
    """Parks the gated session raised inside a tool call (CAPTCHA, bot wall, stuck). The
    tool server turns them into tool errors for the model, so they are kept here and
    outrank whatever the model asks for (BF5, BF6, H9)."""


@dataclass(slots=True)
class ActiveRun:
    """One model run with tools: its claims, job, session and record."""

    claims: JobTokenClaims
    job: GetJobOutput | None = None
    session: ApplySession | None = None
    record: RunRecord = field(default_factory=RunRecord)


class ActiveRuns:
    """Thread-safe map of token ID -> :class:`ActiveRun`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, ActiveRun] = {}

    def open(
        self,
        claims: JobTokenClaims,
        *,
        job: GetJobOutput | None = None,
        session: ApplySession | None = None,
    ) -> ActiveRun:
        """Open the run for ``claims``; a token can back only one run."""
        if job is not None and job.opportunity_id != claims.opportunity_id:
            msg = "the run's job must be the token's opportunity"
            raise ValueError(msg)
        if session is not None and (
            session.member_id != claims.member_id or session.opportunity_id != claims.opportunity_id
        ):
            msg = "the run's browser session must belong to the token's member and opportunity"
            raise ValueError(msg)
        run = ActiveRun(claims=claims, job=job, session=session)
        with self._lock:
            if claims.token_id in self._runs:
                msg = f"a run is already open for token {claims.token_id}"
                raise ValueError(msg)
            self._runs[claims.token_id] = run
        return run

    def close(self, token_id: str) -> ActiveRun | None:
        """Close and return the run (None when it was not open)."""
        with self._lock:
            return self._runs.pop(token_id, None)

    def get(self, ctx: ToolContext) -> ActiveRun:
        """Return the caller's run or raise :class:`ToolAuthError` (TM9)."""
        claims = ctx.claims
        with self._lock:
            run = self._runs.get(claims.token_id)
        if run is None or run.claims != claims:
            msg = "no active run for this job token"
            raise ToolAuthError(msg)
        return run

    def session(self, ctx: ToolContext) -> ApplySession:
        """Return the caller's gated browser session or raise :class:`ToolAuthError`."""
        run = self.get(ctx)
        if run.session is None:
            msg = "this run has no browser session"
            raise ToolAuthError(msg)
        return run.session

    def __len__(self) -> int:
        with self._lock:
            return len(self._runs)
