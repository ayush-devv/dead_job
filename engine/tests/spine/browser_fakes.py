"""A fake gated browser session, session factory, adapters and browser-like tool
handlers, for spine tests. No browser, no network."""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from pydantic import JsonValue

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    ApplyContext,
    ApplyJob,
    ApplyOutcome,
    ApplySession,
    ApplyStatus,
    FillReport,
)
from snoozehire.contracts.driver import StepResult, StepSpec, Usage
from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.tools import (
    ActInput,
    ActOutput,
    EvidenceKind,
    EvidenceRef,
    ExtractInput,
    ExtractOutput,
    FillCredentialInput,
    FillOtpInput,
    FillOtpOutput,
    FillOtpStatus,
    ObserveInput,
    ObserveOutput,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
    ToolContext,
    ToolName,
    ToolOk,
)
from snoozehire.mcp import ActiveRuns, HandlerRegistry
from snoozehire.mcp.access import EngineToolAccess

__all__ = [
    "FakeAdapter",
    "FakeSession",
    "FakeSessions",
    "ToolCallingDriver",
    "register_browser_tools",
]

_SHA = "0" * 64


class FakeSession:
    """An :class:`ApplySession` with scripted ``act`` and ``submit`` answers."""

    def __init__(
        self,
        member_id: str,
        opportunity_id: str,
        *,
        acts: Iterable[ActOutput] = (),
        submit: SubmitApplicationOutput | None = None,
    ) -> None:
        self._member_id = member_id
        self._opportunity_id = opportunity_id
        self._acts = deque(acts)
        self._submit = submit or SubmitApplicationOutput(
            status=SubmitStatus.SUBMITTED, confirmation_url="http://127.0.0.1:8000/confirmation"
        )
        self.actions: list[str] = []
        self.closed = False

    @property
    def member_id(self) -> str:
        return self._member_id

    @property
    def opportunity_id(self) -> str:
        return self._opportunity_id

    async def current_url(self) -> str:
        return "http://127.0.0.1:8000/jobs/backend-1/apply"

    async def goto(self, url: str) -> None:
        self.actions.append(f"goto:{url}")

    async def html(self) -> str:
        return "<form></form>"

    async def observe(self, request: ObserveInput) -> ObserveOutput:
        self.actions.append("observe")
        return ObserveOutput(url=await self.current_url(), title="Apply")

    async def act(self, request: ActInput) -> ActOutput:
        self.actions.append(f"act:{request.action.value}:{request.target}")
        return self._acts.popleft() if self._acts else ActOutput(ok=True)

    async def extract(self, request: ExtractInput) -> ExtractOutput:
        return ExtractOutput()

    async def fill_credential(self, request: FillCredentialInput) -> ToolOk:
        return ToolOk(ok=True)

    async def fill_otp(self, request: FillOtpInput) -> FillOtpOutput:
        return FillOtpOutput(status=FillOtpStatus.FILLED, reads_used=1)

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        self.actions.append(f"submit:{request.target}")
        return self._submit

    async def save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        return EvidenceRef(kind=kind, path=f"/evidence/{label}", sha256=_SHA)


def _default_session(job: ApplyJob) -> FakeSession:
    return FakeSession(job.member_id, job.opportunity_id)


class FakeSessions:
    """A :class:`SessionFactory` that hands out :class:`FakeSession` objects."""

    def __init__(self, make: Callable[[ApplyJob], FakeSession] | None = None) -> None:
        self._make: Callable[[ApplyJob], FakeSession] = make or _default_session
        self.opened: list[FakeSession] = []

    def open(self, job: ApplyJob) -> AbstractAsyncContextManager[ApplySession]:
        return self._open(job)

    @asynccontextmanager
    async def _open(self, job: ApplyJob) -> AsyncGenerator[ApplySession]:
        session = self._make(job)
        self.opened.append(session)
        try:
            yield session
        finally:
            session.closed = True


# --------------------------------------------------------------------------- browser-like tools


class _SessionAct:
    def __init__(self, runs: ActiveRuns) -> None:
        self._runs = runs

    async def __call__(self, ctx: ToolContext, args: ActInput, /) -> ActOutput:
        return await self._runs.session(ctx).act(args)


class _SessionSubmit:
    def __init__(self, runs: ActiveRuns) -> None:
        self._runs = runs

    async def __call__(
        self, ctx: ToolContext, args: SubmitApplicationInput, /
    ) -> SubmitApplicationOutput:
        return await self._runs.session(ctx).submit_application(args)


class _SessionObserve:
    def __init__(self, runs: ActiveRuns) -> None:
        self._runs = runs

    async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> ObserveOutput:
        return await self._runs.session(ctx).observe(args)


def register_browser_tools(registry: HandlerRegistry, runs: ActiveRuns) -> None:
    """Register browser-module-style handlers that reach the run's gated session."""
    registry.register(ToolName.ACT, _SessionAct(runs))
    registry.register(ToolName.SUBMIT_APPLICATION, _SessionSubmit(runs))
    registry.register(ToolName.OBSERVE, _SessionObserve(runs))


@dataclass
class ToolCall:
    name: ToolName
    arguments: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


class ToolCallingDriver:
    """A driver that behaves like a model run with tools: it takes a grant from the
    tool access (as ``ClaudeCodeDriver`` does), makes scripted tool calls through the
    registry, releases the grant and returns a scripted result. It never calls a model."""

    def __init__(
        self,
        access: EngineToolAccess,
        registry: HandlerRegistry,
        tokens_check: Callable[[str], Any],
        calls: Iterable[ToolCall],
        *,
        result: StepResult | None = None,
    ) -> None:
        self._access = access
        self._registry = registry
        self._verify = tokens_check
        self._calls = list(calls)
        self._result = result or StepResult.ok(
            None, text="done", usage=Usage(turns=len(self._calls) + 1)
        )
        self.specs: list[StepSpec] = []
        self.replies: list[dict[str, JsonValue] | str] = []

    @property
    def name(self) -> str:
        return "tool-calling-fake"

    async def run(self, spec: StepSpec) -> StepResult:
        self.specs.append(spec)
        grant = self._access.grant(spec)
        try:
            claims = self._verify(grant.token.get_secret_value())
            ctx = ToolContext(claims=claims)
            for call in self._calls:
                try:
                    self.replies.append(await self._registry.call(ctx, call.name, call.arguments))
                except Exception as exc:  # the model would see a tool error
                    self.replies.append(f"error: {exc}")
        finally:
            self._access.release(grant)
        return self._result.model_copy(update={"kind": spec.kind, "name": spec.name})


# --------------------------------------------------------------------------- tier-1 adapter


class FakeAdapter:
    """A tier-1 :class:`ApplyAdapter` with scripted results."""

    def __init__(
        self,
        name: str = "testbed",
        *,
        confidence: float = 0.9,
        fill: FillReport | Exception | None = None,
        submit: ApplyOutcome | None = None,
        verify: ApplyOutcome | None = None,
    ) -> None:
        self._name = name
        self._confidence = confidence
        self._fill = fill if fill is not None else FillReport(fields_filled=5, ready_to_submit=True)
        self._submit = submit or ApplyOutcome(
            status=ApplyStatus.SUBMITTED, confirmation_url="http://127.0.0.1:8000/confirmation"
        )
        self._verify = verify
        self.calls: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def portal(self) -> PortalKind:
        return PortalKind.TESTBED

    @property
    def contract_version(self) -> str:
        return CONTRACT_VERSION

    def detect(self, url: str, html: str | None = None) -> float:
        return self._confidence if "127.0.0.1" in url else 0.0

    async def fill(self, ctx: ApplyContext) -> FillReport:
        self.calls.append("fill")
        if isinstance(self._fill, Exception):
            raise self._fill
        return self._fill

    async def submit(self, ctx: ApplyContext) -> ApplyOutcome:
        self.calls.append("submit")
        await ctx.session.submit_application(SubmitApplicationInput(target="e9"))
        return self._submit

    async def verify(self, ctx: ApplyContext) -> ApplyOutcome:
        self.calls.append("verify")
        return self._verify or self._submit
