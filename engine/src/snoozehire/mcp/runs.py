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
  run's outcome from this record, never from what the model says it did;
* an :class:`AnswerSink` (apply runs): every answer ``lookup_answer`` hands the run is
  added to it, so the gated session can refuse values that came from nowhere (QA1).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from snoozehire.contracts.adapters import ApplySession
from snoozehire.contracts.errors import BudgetExceeded, ToolAuthError
from snoozehire.contracts.jobs import ParkInfo, ParkReason
from snoozehire.contracts.policy import BudgetKind
from snoozehire.contracts.resume import AnswerValue
from snoozehire.contracts.tools import (
    ActOutput,
    GetJobOutput,
    JobTokenClaims,
    ParkJobInput,
    SubmitApplicationOutput,
    ToolContext,
)

__all__ = ["ActiveRun", "ActiveRuns", "AnswerSink", "ChoiceFields", "RunRecord"]


@runtime_checkable
class AnswerSink(Protocol):
    """Collects the answers a run was given (``browser.values.KnownValues``, QA1)."""

    def add_answer(self, question: str, value: AnswerValue) -> None:
        """Allow every form text of ``value``, the answer to ``question``."""
        ...


@runtime_checkable
class ChoiceFields(Protocol):
    """A session that remembers the dropdowns it last showed (``GatedSession``)."""

    def field_choices(self, ref: str) -> tuple[str, list[str]] | None:
        """The label and options the last ``observe`` showed for ``ref``, or None."""
        ...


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
    answers: AnswerSink | None = None
    max_calls: int | None = None
    """The turns left of the application's budget (T7): every tool call takes a model
    turn, so no more calls than this are served, whatever the model CLI's own limit does
    (seen live: a step asked for at most 38 turns made 68 tool calls)."""
    calls: int = 0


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
        answers: AnswerSink | None = None,
        max_calls: int | None = None,
    ) -> ActiveRun:
        """Open the run for ``claims``; a token can back only one run. ``max_calls``
        caps the tool calls served (the step's turn limit, T7)."""
        if job is not None and job.opportunity_id != claims.opportunity_id:
            msg = "the run's job must be the token's opportunity"
            raise ValueError(msg)
        if session is not None and (
            session.member_id != claims.member_id or session.opportunity_id != claims.opportunity_id
        ):
            msg = "the run's browser session must belong to the token's member and opportunity"
            raise ValueError(msg)
        run = ActiveRun(
            claims=claims, job=job, session=session, answers=answers, max_calls=max_calls
        )
        with self._lock:
            if claims.token_id in self._runs:
                msg = f"a run is already open for token {claims.token_id}"
                raise ValueError(msg)
            self._runs[claims.token_id] = run
        return run

    def count_call(self, ctx: ToolContext) -> None:
        """Count one tool call of the caller's run; raise :class:`BudgetExceeded` past
        the run's turn limit (T7). The first refusal parks the job on its budget (the
        member may give it a fresh one); a call outside any run is not counted."""
        with self._lock:
            run = self._runs.get(ctx.claims.token_id)
            if run is None or run.claims != ctx.claims or run.max_calls is None:
                return
            run.calls += 1
            if run.calls <= run.max_calls:
                return
            info = ParkInfo(
                reason=ParkReason.BUDGET_EXCEEDED,
                detail=f"the AI turn budget of this step ({run.max_calls}) is used up",
                action="give the job a fresh AI budget, or apply by hand",
                step="apply",
            )
            if not any(
                (p.reason, p.detail) == (info.reason, info.detail) for p in run.record.engine_parks
            ):
                run.record.engine_parks.append(info)
            limit = float(run.max_calls)
        raise BudgetExceeded(
            BudgetKind.LLM_TURNS_PER_APPLICATION,
            limit=limit,
            used=limit,
            detail="no turns left: stop now and reply with a one-line summary",
        )

    def close(self, token_id: str) -> ActiveRun | None:
        """Close and return the run (None when it was not open)."""
        with self._lock:
            return self._runs.pop(token_id, None)

    def found_on(self, ctx: ToolContext) -> str | None:
        """Where the engine found the caller's job (``get_job``), or None."""
        try:
            job = self.get(ctx).job
        except ToolAuthError:
            return None
        return job.found_on if job is not None else None

    def job_country(self, ctx: ToolContext) -> str | None:
        """The country of the caller's job as the engine recorded it, or None."""
        try:
            job = self.get(ctx).job
        except ToolAuthError:
            return None
        return job.country if job is not None else None

    def job_company(self, ctx: ToolContext) -> str | None:
        """The employer of the caller's job as the engine recorded it, or None."""
        try:
            job = self.get(ctx).job
        except ToolAuthError:
            return None
        return job.company if job is not None else None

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

    def field_choices(self, ctx: ToolContext, ref: str) -> tuple[str, list[str]] | None:
        """The label and options of a dropdown the caller's own session last showed, or
        None (no run for this token, no session, or no such dropdown; TM9)."""
        try:
            session = self.session(ctx)
        except ToolAuthError:
            return None
        return session.field_choices(ref) if isinstance(session, ChoiceFields) else None

    async def record_answer(self, ctx: ToolContext, question: str, value: AnswerValue) -> None:
        """Add an answer ``lookup_answer`` returned to the caller's run (QA1); a call
        outside any run, or a run without a sink, records nothing."""
        with self._lock:
            run = self._runs.get(ctx.claims.token_id)
        if run is None or run.claims != ctx.claims or run.answers is None:
            return
        run.answers.add_answer(question, value)

    def __len__(self) -> int:
        with self._lock:
            return len(self._runs)
