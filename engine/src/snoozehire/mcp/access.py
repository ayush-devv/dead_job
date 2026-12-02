"""Tool access for one model run: token, MCP URL and the staged run context (TM9).

A driver that starts a model run with tools calls :meth:`EngineToolAccess.grant` for
the step. That issues a job token limited to the step's tools, member and opportunity,
and opens the :class:`~snoozehire.mcp.runs.ActiveRun` that handlers reach. When the
run ends the driver calls :meth:`EngineToolAccess.release`, which revokes the token and
closes the run, so the token dies with the run (ADR-0007 control 1).

The spine can attach the job description and the gated browser session to the next
run in the current task with :meth:`EngineToolAccess.staged`. Staging uses a context
variable, so it never leaks to another concurrent run.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.adapters import ApplySession
from snoozehire.contracts.driver import StepSpec
from snoozehire.contracts.tools import GetJobOutput, JobTokenClaims, ToolName

from .runs import ActiveRun, ActiveRuns, AnswerSink
from .tokens import MAX_TOKEN_TTL, JobTokenService

__all__ = ["EngineToolAccess", "StagedRun", "ToolAccess", "ToolGrant"]

_TTL_SLACK = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class ToolGrant:
    """What a run needs to reach the engine tools: URL, bearer token, claims."""

    url: str
    token: SecretStr
    claims: JobTokenClaims


@runtime_checkable
class ToolAccess(Protocol):
    """Grants and releases engine tool access for one model step."""

    def grant(self, spec: StepSpec) -> ToolGrant:
        """Issue a token scoped to ``spec`` and open its run."""
        ...

    def release(self, grant: ToolGrant) -> ActiveRun | None:
        """Revoke the token and close the run; returns the closed run."""
        ...


@dataclass(slots=True)
class StagedRun:
    """Context the spine attaches to the next run of one member and opportunity."""

    member_id: MemberId
    opportunity_id: OpportunityId | None
    job: GetJobOutput | None = None
    session: ApplySession | None = None
    answers: AnswerSink | None = None
    """Where ``lookup_answer`` answers go, so the session can trace typed values (QA1)."""
    runs: list[ActiveRun] = field(default_factory=list[ActiveRun])
    """Every run opened while staged, in order (normally one)."""


_staged: contextvars.ContextVar[StagedRun | None] = contextvars.ContextVar(
    "snoozehire_staged_run", default=None
)


def _tool_names(names: list[str]) -> frozenset[ToolName]:
    try:
        return frozenset(ToolName(n) for n in names)
    except ValueError as exc:
        msg = f"step asks for a tool that is not an engine tool: {exc}"
        raise ValueError(msg) from None


class EngineToolAccess:
    """:class:`ToolAccess` backed by the engine's token service and tool server."""

    def __init__(
        self, tokens: JobTokenService, runs: ActiveRuns, url: str | Callable[[], str]
    ) -> None:
        self._tokens = tokens
        self._runs = runs
        self._url = url

    @property
    def url(self) -> str:
        """The MCP endpoint runs connect to."""
        return self._url() if callable(self._url) else self._url

    @contextmanager
    def staged(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId | None,
        *,
        job: GetJobOutput | None = None,
        session: ApplySession | None = None,
        answers: AnswerSink | None = None,
    ) -> Generator[StagedRun]:
        """Attach ``job``, ``session`` and ``answers`` to runs started in this task (TM9)."""
        staged = StagedRun(member_id, opportunity_id, job=job, session=session, answers=answers)
        reset = _staged.set(staged)
        try:
            yield staged
        finally:
            _staged.reset(reset)

    def grant(self, spec: StepSpec) -> ToolGrant:
        """Issue a token for exactly ``spec.tools``, valid a little past its timeout."""
        tools = _tool_names(spec.tools)
        ttl = min(timedelta(seconds=spec.timeout_s) + _TTL_SLACK, MAX_TOKEN_TTL)
        staged = _staged.get()
        if staged is not None and (
            staged.member_id != spec.member_id or staged.opportunity_id != spec.opportunity_id
        ):
            msg = "the staged run belongs to another member or opportunity"
            raise ValueError(msg)
        issued = self._tokens.issue(spec.member_id, spec.opportunity_id, tools, ttl=ttl)
        try:
            run = self._runs.open(
                issued.claims,
                job=staged.job if staged else None,
                session=staged.session if staged else None,
                answers=staged.answers if staged else None,
                max_calls=spec.max_tool_calls,  # T7, enforced by the engine itself
            )
        except Exception:
            self._tokens.revoke(issued.claims.token_id)
            raise
        if staged is not None:
            staged.runs.append(run)
        return ToolGrant(url=self.url, token=issued.token, claims=issued.claims)

    def release(self, grant: ToolGrant) -> ActiveRun | None:
        """Revoke the run's token and close the run."""
        self._tokens.revoke(grant.claims.token_id)
        return self._runs.close(grant.claims.token_id)
