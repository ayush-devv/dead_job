"""R1/BF2: the apply executor's session wrapper brackets every call that can change the
page in the attempt record, so an interrupted attempt that sent nothing can be told
apart from one that may have (see ``JobWorkflow._apply``)."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from snoozehire.contracts.adapters import ApplyJob, ApplyStatus
from snoozehire.contracts.errors import GateRefusalCode, GateRefused
from snoozehire.contracts.jobs import JobPosting, PortalKind
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    ActOutput,
    ObserveInput,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    ToolName,
)
from snoozehire.mcp import ActiveRuns, HandlerRegistry, JobTokenService, register_spine_tools
from snoozehire.mcp.access import EngineToolAccess
from snoozehire.spine.apply import (
    AdapterApplyExecutor,
    AgentApplyExecutor,
    RecordingSession,
    allowed_hosts,
)
from snoozehire.spine.attempts import AttemptLedger, FileAttemptLedger
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import (
    FakeAdapter,
    FakeSession,
    FakeSessions,
    ToolCall,
    ToolCallingDriver,
    register_browser_tools,
)
from tests.spine.test_apply_executors import NO_DRIVER

_OPP = "opp-1"
_CLICK = ActInput(target="e1", action=ActAction.CLICK)


class _Watching(FakeSession):
    """Notes the stored ``page_call`` while each call runs; ``fail`` raises inside."""

    def __init__(self, ledger: AttemptLedger, fail: BaseException | None = None) -> None:
        super().__init__("asha", _OPP)
        self._ledger = ledger
        self.fail = fail
        self.seen: list[str | None] = []

    async def _note(self) -> None:
        self.seen.append((await self._ledger.get("asha", _OPP)).page_call)
        if self.fail is not None:
            raise self.fail

    async def act(self, request: ActInput) -> ActOutput:
        await self._note()
        return await super().act(request)

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        await self._note()
        return await super().submit_application(request)

    async def goto(self, url: str) -> None:
        await self._note()
        await super().goto(url)


async def _page_call(ledger: AttemptLedger) -> str | None:
    return (await ledger.get("asha", _OPP)).page_call


async def test_page_calls_are_busy_while_they_run_and_idle_after(tmp_path: Path) -> None:
    ledger = FileAttemptLedger(tmp_path)
    inner = _Watching(ledger)
    session = RecordingSession(inner, ledger)
    await session.mark_idle()
    assert await _page_call(ledger) == "idle"

    await session.goto("http://127.0.0.1:8000/apply")
    await session.act(_CLICK)
    await session.submit_application(SubmitApplicationInput(target="e9"))

    assert inner.seen == ["busy", "busy", "busy"]  # durable before each call
    assert await _page_call(ledger) == "idle"


async def test_reading_the_page_is_not_a_page_call(tmp_path: Path) -> None:
    ledger = FileAttemptLedger(tmp_path)
    session = RecordingSession(FakeSession("asha", _OPP), ledger)

    await session.observe(ObserveInput())
    await session.html()

    assert await _page_call(ledger) is None


async def test_an_engine_error_ends_the_call_idle(tmp_path: Path) -> None:
    # Engine errors surface between whole gated actions (the BF2 backstop already ran).
    ledger = FileAttemptLedger(tmp_path)
    refused = GateRefused(GateRefusalCode.UNKNOWN_TARGET, "no such element")
    session = RecordingSession(_Watching(ledger, refused), ledger)

    with pytest.raises(GateRefused):
        await session.act(_CLICK)

    assert await _page_call(ledger) == "idle"


async def test_any_other_failure_stays_busy_for_good(tmp_path: Path) -> None:
    # A crash-like error mid-call may have pressed something: never cleared (fail closed),
    # not even by a later call that succeeds.
    ledger = FileAttemptLedger(tmp_path)
    inner = _Watching(ledger, RuntimeError("browser died"))
    session = RecordingSession(inner, ledger)

    with pytest.raises(RuntimeError):
        await session.act(_CLICK)
    assert await _page_call(ledger) == "busy"

    inner.fail = None  # the browser is back
    await session.act(_CLICK)
    assert await _page_call(ledger) == "busy"


def _job(posting: JobPosting) -> ApplyJob:
    url = posting.apply_route.url or ""
    return ApplyJob(
        member_id="asha",
        opportunity_id=_OPP,
        posting=posting,
        apply_url=url,
        portal=PortalKind.TESTBED,
        allowed_hosts=allowed_hosts(url, PortalKind.TESTBED),
        idempotency_key=IdempotencyKey.for_submit("asha", _OPP),
        resume=ResumeArtifact(
            path="/data/asha/resumes/opp-1/resume.pdf",
            sha256="a" * 64,
            format=OutputFormat.PDF,
            page_count=1,
        ),
    )


async def test_both_tiers_bracket_their_page_calls(
    tmp_path: Path, sample_posting: JobPosting
) -> None:
    ledger = FileAttemptLedger(tmp_path)
    sessions = FakeSessions(lambda job: _Watching(ledger))

    tier1 = AdapterApplyExecutor(
        [FakeAdapter()],
        sessions,
        lambda member: StaticAnswerProvider({}),
        InMemoryPolicy(),
        attempts=ledger,
    )
    outcome = await tier1.apply(_job(sample_posting), driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.SUBMITTED

    tokens, runs, registry = JobTokenService(), ActiveRuns(), HandlerRegistry()
    register_spine_tools(registry, runs)
    register_browser_tools(registry, runs)
    access = EngineToolAccess(tokens, runs, "http://127.0.0.1:1/mcp")
    tier2 = AgentApplyExecutor(access, sessions, attempts=ledger)
    calls = (
        ToolCall(ToolName.ACT, {"target": "e3", "action": "click"}),
        ToolCall(ToolName.SUBMIT_APPLICATION, {"target": "e42"}),
    )
    driver = ToolCallingDriver(access, registry, tokens.verify, calls)
    outcome = await tier2.apply(_job(sample_posting), driver=driver)
    assert outcome.status is ApplyStatus.SUBMITTED

    first, second = (cast("_Watching", s) for s in sessions.opened)
    assert first.seen == ["busy"]  # tier 1's gated Submit
    assert second.seen == ["busy", "busy"]  # tier 2's click, then its Submit
    assert await _page_call(ledger) == "idle"


async def test_without_a_ledger_nothing_is_recorded(tmp_path: Path) -> None:
    ledger = FileAttemptLedger(tmp_path)
    session = RecordingSession(FakeSession("asha", _OPP))

    await session.mark_idle()
    await session.act(_CLICK)

    assert await _page_call(ledger) is None
