"""Apply executors: tier 2 decides from engine-observed facts only, tier 1 runs
detect -> fill -> submit -> verify (ADR-0005, BF2, BF5, BF9, X2, S3, S7, TM9)."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager

import pytest

from snoozehire.contracts.adapters import (
    ApplyJob,
    ApplyOutcome,
    ApplySession,
    ApplyStatus,
    FillReport,
)
from snoozehire.contracts.driver import (
    BrainDriver,
    StepKind,
    StepResult,
    StepSpec,
    StepStatus,
    Usage,
)
from snoozehire.contracts.errors import AccountHealthWarning, AdapterError, Blocked, FailureKind
from snoozehire.contracts.jobs import JobPosting, ParkReason, PortalKind
from snoozehire.contracts.policy import IdempotencyKey, ModuleName, PauseReason
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact, ScreeningQuestion
from snoozehire.contracts.tools import (
    ActOutput,
    SubmitApplicationOutput,
    SubmitStatus,
    ToolName,
)
from snoozehire.mcp import ActiveRuns, HandlerRegistry, JobTokenService, register_spine_tools
from snoozehire.mcp.access import EngineToolAccess
from snoozehire.spine.apply import (
    APPLY_TOOLS,
    AdapterApplyExecutor,
    AgentApplyExecutor,
    allowed_hosts,
    get_job_output,
)
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import (
    FakeAdapter,
    FakeSession,
    FakeSessions,
    ToolCall,
    ToolCallingDriver,
    register_browser_tools,
)
from tests.spine.harness import ScriptedExecutor


@pytest.fixture
def job(sample_posting: JobPosting) -> ApplyJob:
    url = sample_posting.apply_route.url or ""
    return ApplyJob(
        member_id="asha",
        opportunity_id="opp-1",
        posting=sample_posting,
        apply_url=url,
        portal=PortalKind.TESTBED,
        allowed_hosts=allowed_hosts(url, PortalKind.TESTBED),
        idempotency_key=IdempotencyKey.for_submit("asha", "opp-1"),
        resume=ResumeArtifact(
            path="/data/asha/resumes/opp-1/resume.pdf",
            sha256="a" * 64,
            format=OutputFormat.PDF,
            page_count=1,
        ),
    )


class Tier2:
    """Wires the tier-2 executor to a real registry, token service and active runs."""

    def __init__(self, sessions: FakeSessions) -> None:
        self.tokens = JobTokenService()
        self.runs = ActiveRuns()
        self.registry = HandlerRegistry()
        register_spine_tools(self.registry, self.runs)
        register_browser_tools(self.registry, self.runs)
        self.access = EngineToolAccess(self.tokens, self.runs, "http://127.0.0.1:1/mcp")
        self.executor = AgentApplyExecutor(self.access, sessions)

    def driver(self, *calls: ToolCall, result: StepResult | None = None) -> ToolCallingDriver:
        return ToolCallingDriver(
            self.access, self.registry, self.tokens.verify, calls, result=result
        )


SUBMIT = ToolCall(ToolName.SUBMIT_APPLICATION, {"target": "e42"})
CLICK = ToolCall(ToolName.ACT, {"target": "e3", "action": "click"})
GET_JOB = ToolCall(ToolName.GET_JOB)


# --------------------------------------------------------------------------- tier 2


async def test_tier2_submit_through_the_gate(job: ApplyJob) -> None:
    sessions = FakeSessions()
    t2 = Tier2(sessions)
    driver = t2.driver(GET_JOB, CLICK, SUBMIT)

    outcome = await t2.executor.apply(job, driver=driver)

    assert outcome.status is ApplyStatus.SUBMITTED
    assert outcome.confirmation_url == "http://127.0.0.1:8000/confirmation"
    session = sessions.opened[0]
    assert session.actions == ["act:click:e3", "submit:e42"]
    assert session.closed
    # get_job told the run only about its own job.
    job_reply = driver.replies[0]
    assert isinstance(job_reply, dict)
    assert job_reply["opportunity_id"] == "opp-1"
    assert job_reply["allowed_hosts"] == ["127.0.0.1"]
    # The token died with the run and the run was closed (TM9).
    assert t2.tokens.active_count == 0
    assert len(t2.runs) == 0


async def test_tier2_run_spec(job: ApplyJob) -> None:
    t2 = Tier2(FakeSessions())
    driver = t2.driver(SUBMIT)
    await t2.executor.apply(job, driver=driver)
    (spec,) = driver.specs
    assert spec.kind is StepKind.APPLY
    assert spec.max_turns == 40
    assert spec.tools == [t.value for t in APPLY_TOOLS]
    assert ToolName.SEND_EMAIL.value not in spec.tools  # an apply run cannot send mail (S3)
    assert spec.timeout_s == 1800


async def test_tier2_backstop_hit_is_submitted_unplanned(job: ApplyJob) -> None:
    unplanned = ActOutput(
        ok=True,
        url="http://127.0.0.1:8000/thanks",
        confirmation_detected=True,
        submitted_unplanned=True,
    )
    sessions = FakeSessions(lambda j: FakeSession(j.member_id, j.opportunity_id, acts=[unplanned]))
    t2 = Tier2(sessions)
    outcome = await t2.executor.apply(job, driver=t2.driver(CLICK))
    assert outcome.status is ApplyStatus.SUBMITTED_UNPLANNED
    assert outcome.confirmation_url == "http://127.0.0.1:8000/thanks"


async def test_tier2_unconfirmed_submit_is_unknown(job: ApplyJob) -> None:
    unknown = SubmitApplicationOutput(status=SubmitStatus.UNKNOWN, detail="form still shown")
    sessions = FakeSessions(lambda j: FakeSession(j.member_id, j.opportunity_id, submit=unknown))
    t2 = Tier2(sessions)
    outcome = await t2.executor.apply(job, driver=t2.driver(SUBMIT))
    assert outcome.status is ApplyStatus.UNKNOWN


async def test_tier2_gate_refusal_is_not_a_submit(job: ApplyJob) -> None:
    refused = SubmitApplicationOutput(status=SubmitStatus.REFUSED, refusal="kill_switch")
    sessions = FakeSessions(lambda j: FakeSession(j.member_id, j.opportunity_id, submit=refused))
    t2 = Tier2(sessions)
    outcome = await t2.executor.apply(job, driver=t2.driver(SUBMIT))
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.LOW_CONFIDENCE


async def test_tier2_park_job_parks(job: ApplyJob) -> None:
    t2 = Tier2(FakeSessions())
    park = ToolCall(ToolName.PARK_JOB, {"reason": "needs_answer", "detail": "visa sponsorship?"})
    outcome = await t2.executor.apply(job, driver=t2.driver(GET_JOB, park))
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.NEEDS_ANSWER
    assert outcome.park.step == "apply"


async def test_tier2_park_keeps_the_question_for_the_member(job: ApplyJob) -> None:
    t2 = Tier2(FakeSessions())
    park = ToolCall(
        ToolName.PARK_JOB,
        {
            "reason": "needs_answer",
            "detail": "no saved answer",
            "question": {"text": "Will you need visa sponsorship?", "field_type": "radio"},
        },
    )
    outcome = await t2.executor.apply(job, driver=t2.driver(park))
    assert outcome.park is not None
    assert "Will you need visa sponsorship?" in outcome.park.detail
    assert outcome.park.action == "answer the question, then resume the job"


async def test_tier2_model_claims_are_not_trusted(job: ApplyJob) -> None:
    claim = StepResult.ok({"status": "submitted"}, text="I submitted it!", usage=Usage(turns=3))
    t2 = Tier2(FakeSessions())
    outcome = await t2.executor.apply(job, driver=t2.driver(GET_JOB, result=claim))
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.LOW_CONFIDENCE


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (StepStatus.MAX_TURNS, "max turns", ParkReason.STUCK),
        (StepStatus.TIMEOUT, "slow", ParkReason.STUCK),
        (StepStatus.BUDGET_EXCEEDED, "T7", ParkReason.BUDGET_EXCEEDED),
        (StepStatus.ERROR, "token_invalid: rejected", ParkReason.TOKEN_INVALID),
    ],
)
async def test_tier2_step_failures_park(
    job: ApplyJob, status: StepStatus, error: str, expected: ParkReason
) -> None:
    t2 = Tier2(FakeSessions())
    result = StepResult.failed(status, error)
    outcome = await t2.executor.apply(job, driver=t2.driver(result=result))
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert outcome.park.reason is expected


async def test_tier2_other_errors_are_retriable(job: ApplyJob) -> None:
    t2 = Tier2(FakeSessions())
    result = StepResult.failed(StepStatus.ERROR, "cli_failed: exit 1")
    outcome = await t2.executor.apply(job, driver=t2.driver(result=result))
    assert outcome.status is ApplyStatus.FAILED
    assert outcome.failure is FailureKind.RETRIABLE


async def test_tier2_session_open_can_park(job: ApplyJob) -> None:
    class BlockedSessions(FakeSessions):
        def open(self, job: ApplyJob) -> AbstractAsyncContextManager[ApplySession]:
            raise Blocked(ParkReason.CAPTCHA, "captcha before the form")

    t2 = Tier2(BlockedSessions())
    outcome = await t2.executor.apply(job, driver=t2.driver())
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.CAPTCHA


def test_get_job_output_and_hosts(job: ApplyJob) -> None:
    out = get_job_output(job, "playbook-testbed")
    assert out.playbook == "playbook-testbed"
    assert out.cover_letter_available is False
    assert allowed_hosts("https://boards.greenhouse.io/acme/jobs/1", PortalKind.GREENHOUSE) == [
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
    ]
    assert allowed_hosts("", PortalKind.LEVER) == ["jobs.lever.co"]


# --------------------------------------------------------------------------- tier 1


def _tier1(
    adapter: FakeAdapter | None = None,
    *,
    fallback: ScriptedExecutor | None = None,
    policy: InMemoryPolicy | None = None,
) -> tuple[AdapterApplyExecutor, FakeSessions, InMemoryPolicy]:
    sessions = FakeSessions()
    policy = policy or InMemoryPolicy()
    adapters = [adapter] if adapter else []
    executor = AdapterApplyExecutor(
        adapters,
        sessions,
        lambda member: StaticAnswerProvider({}),
        policy,
        fallback=fallback,
    )
    return executor, sessions, policy


class _NoDriver:
    @property
    def name(self) -> str:
        return "none"

    async def run(self, spec: StepSpec) -> StepResult:
        msg = "tier 1 must not call a model"
        raise AssertionError(msg)


NO_DRIVER: BrainDriver = _NoDriver()


async def test_tier1_detect_fill_submit(job: ApplyJob, sample_posting: JobPosting) -> None:
    adapter = FakeAdapter()
    executor, sessions, _ = _tier1(adapter)
    assert executor.known_portal(sample_posting)
    outcome = await executor.apply(job, driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.SUBMITTED
    assert adapter.calls == ["fill", "submit"]
    assert sessions.opened[0].actions == ["submit:e9"]


async def test_tier1_unconfirmed_submit_is_verified(job: ApplyJob) -> None:
    adapter = FakeAdapter(
        submit=ApplyOutcome(status=ApplyStatus.UNKNOWN),
        verify=ApplyOutcome(status=ApplyStatus.SUBMITTED, confirmation_text="Thanks for applying"),
    )
    executor, _, _ = _tier1(adapter)
    outcome = await executor.apply(job, driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.SUBMITTED
    assert adapter.calls == ["fill", "submit", "verify"]


async def test_tier1_dry_run_never_submits(job: ApplyJob) -> None:
    adapter = FakeAdapter()
    executor, sessions, _ = _tier1(adapter)
    outcome = await executor.apply(job.model_copy(update={"dry_run": True}), driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.READY
    assert adapter.calls == ["fill"]
    assert sessions.opened[0].actions == []


async def test_tier1_unanswered_questions_park(job: ApplyJob) -> None:
    report = FillReport(unanswered=[ScreeningQuestion(text="Do you need a visa?")])
    executor, _, _ = _tier1(FakeAdapter(fill=report))
    outcome = await executor.apply(job, driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.NEEDS_ANSWER
    assert "visa" in outcome.park.detail


@pytest.mark.parametrize(
    ("error", "status", "reason"),
    [
        (Blocked(ParkReason.CAPTCHA, "captcha"), ApplyStatus.PARKED, ParkReason.CAPTCHA),
        (
            AdapterError("testbed", FailureKind.PERMANENT, "selector gone"),
            ApplyStatus.PARKED,
            ParkReason.ADAPTER_FAILED,
        ),
        (AdapterError("testbed", FailureKind.RETRIABLE, "502"), ApplyStatus.FAILED, None),
    ],
)
async def test_tier1_errors(
    job: ApplyJob, error: Exception, status: ApplyStatus, reason: ParkReason | None
) -> None:
    executor, _, _ = _tier1(FakeAdapter(fill=error))
    outcome = await executor.apply(job, driver=NO_DRIVER)
    assert outcome.status is status
    assert (outcome.park.reason if outcome.park else None) is reason


async def test_tier1_linkedin_warning_pauses_every_module(job: ApplyJob) -> None:
    warning = AccountHealthWarning("linkedin", "unusual activity detected")
    executor, _, policy = _tier1(FakeAdapter(fill=warning))
    outcome = await executor.apply(job, driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.ACCOUNT_WARNING
    for module in ModuleName:
        assert await policy.paused_reason("asha", module) is PauseReason.LINKEDIN_WARNING


async def test_tier1_falls_back_to_tier2_or_parks(
    job: ApplyJob, sample_posting: JobPosting
) -> None:
    fallback = ScriptedExecutor()
    executor, _, _ = _tier1(FakeAdapter(confidence=0.1), fallback=fallback)
    assert not executor.known_portal(sample_posting)
    outcome = await executor.apply(job, driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.SUBMITTED
    assert fallback.jobs == [job]

    alone, _, _ = _tier1(None)
    parked = await alone.apply(job, driver=NO_DRIVER)
    assert parked.park is not None
    assert parked.park.reason is ParkReason.UNKNOWN_PORTAL
