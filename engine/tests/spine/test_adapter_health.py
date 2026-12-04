"""R4 + H7: every apply outcome is counted for the adapter that ran; repeated failures
mark it degraded and pause apply through the policy layer, so a broken adapter stops
using budget and tokens instead of retrying every job on every tick."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import CapsConfig, SnoozeHireConfig
from snoozehire.contracts.errors import AdapterError, FailureKind
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    Opportunity,
    ParkInfo,
    ParkReason,
    PortalKind,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import IdempotencyKey, ModuleName
from snoozehire.contracts.resume import FactBank, OutputFormat, Profile, ResumeArtifact
from snoozehire.policy import AutoPause, SqlPolicyService
from snoozehire.spine.apply import (
    TIER2_ADAPTER,
    AdapterApplyExecutor,
    adapter_health,
    allowed_hosts,
)
from snoozehire.spine.runtime import due_opportunities, one_per_held_portal
from snoozehire.spine.services import AdapterHealth
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow
from snoozehire.store.db import Database
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import FakeAdapter, FakeSessions
from tests.spine.harness import Harness, ScriptedExecutor, submitted
from tests.spine.test_apply_executors import NO_DRIVER

ASHA = "asha"


def failed(reason: str = "502", adapter: str | None = "greenhouse") -> ApplyOutcome:
    return ApplyOutcome(
        status=ApplyStatus.FAILED, failure=FailureKind.RETRIABLE, reason=reason, adapter=adapter
    )


def parked(reason: ParkReason, adapter: str | None = "greenhouse") -> ApplyOutcome:
    info = ParkInfo(reason=reason, detail=reason.value, step="apply")
    return ApplyOutcome(status=ApplyStatus.PARKED, reason=info.detail, park=info, adapter=adapter)


class RecordingHealth:
    """An :class:`AdapterHealth` that keeps every result it was given."""

    def __init__(self, degraded: set[str] | None = None) -> None:
        self.results: list[tuple[str, str, bool, str]] = []
        self.degraded = degraded if degraded is not None else set[str]()

    async def record_adapter_result(
        self, member_id: str, adapter: str, *, ok: bool, portal: str = "unknown"
    ) -> bool:
        self.results.append((member_id, adapter, ok, portal))
        return False

    async def degraded_portals(self) -> frozenset[str]:
        return frozenset(self.degraded)


@pytest.fixture
def h(
    tmp_path: Path, asha_config: SnoozeHireConfig, asha_fact_bank: FactBank, asha_profile: Profile
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database.for_sqlite_file(tmp_path / "policy.db")
    await database.create_all()
    yield database
    await database.dispose()


def _posting(base: JobPosting, n: int) -> JobPosting:
    url = f"http://127.0.0.1:8000/jobs/backend-{n}"
    return base.model_copy(
        update={
            "title": f"Backend Engineer {n}",
            "requisition_id": f"TB-{n:04d}",
            "apply_route": ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL, url=url, portal=PortalKind.TESTBED
            ),
            "source_refs": [SourceRef(source=SourceKind.TESTBED, source_job_id=f"backend-{n}")],
        }
    )


# --------------------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (submitted(), True),
        (ApplyOutcome(status=ApplyStatus.READY, reason="dry run"), True),
        (failed(), False),
        (ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.PERMANENT), False),
        (parked(ParkReason.ADAPTER_FAILED), False),
        (parked(ParkReason.SELECTOR_BROKEN), False),
        # Nothing to do with the adapter: never counted either way.
        (ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.EXPIRED), None),
        (parked(ParkReason.CAPTCHA), None),
        (parked(ParkReason.NEEDS_ANSWER), None),
        (parked(ParkReason.UNKNOWN_PORTAL), None),
        (parked(ParkReason.BUDGET_EXCEEDED), None),
        (ApplyOutcome(status=ApplyStatus.UNKNOWN), None),
        (ApplyOutcome(status=ApplyStatus.CLOSED), None),
    ],
)
def test_what_counts_for_an_adapter(outcome: ApplyOutcome, expected: bool | None) -> None:
    assert adapter_health(outcome) is expected


def test_auto_pause_is_an_adapter_health_sink(db: Database) -> None:
    configs = StaticConfigProvider([SnoozeHireConfig(member_id=ASHA)])
    auto = AutoPause(SqlPolicyService(db, configs), db, configs)
    assert isinstance(auto, AdapterHealth)


# --------------------------------------------------------------------------- the executor


def _job(posting: JobPosting) -> ApplyJob:
    url = posting.apply_route.url or ""
    return ApplyJob(
        member_id=ASHA,
        opportunity_id="opp-1",
        posting=posting,
        apply_url=url,
        portal=PortalKind.TESTBED,
        allowed_hosts=allowed_hosts(url, PortalKind.TESTBED),
        idempotency_key=IdempotencyKey.for_submit(ASHA, "opp-1"),
        resume=ResumeArtifact(
            path="/data/asha/resumes/opp-1/resume.pdf",
            sha256="a" * 64,
            format=OutputFormat.PDF,
            page_count=1,
        ),
    )


async def test_executor_names_the_adapter_that_ran(sample_posting: JobPosting) -> None:
    job = _job(sample_posting)
    broken = FakeAdapter("greenhouse", fill=AdapterError("greenhouse", FailureKind.RETRIABLE, "x"))
    tier1 = AdapterApplyExecutor(
        [broken], FakeSessions(), lambda m: StaticAnswerProvider({}), InMemoryPolicy()
    )
    outcome = await tier1.apply(job, driver=NO_DRIVER)
    assert (outcome.status, outcome.adapter) == (ApplyStatus.FAILED, "greenhouse")

    fallback = AdapterApplyExecutor(
        [FakeAdapter(confidence=0.1)],
        FakeSessions(),
        lambda m: StaticAnswerProvider({}),
        InMemoryPolicy(),
        fallback=ScriptedExecutor(),
    )
    outcome = await fallback.apply(job, driver=NO_DRIVER)
    assert (outcome.status, outcome.adapter) == (ApplyStatus.SUBMITTED, TIER2_ADAPTER)


# --------------------------------------------------------------------------- the workflow


async def test_the_record_step_counts_each_outcome_once(
    h: Harness, sample_posting: JobPosting
) -> None:
    health = RecordingHealth()
    services = replace(h.services(), adapter_health=health)
    outcomes = [failed(), submitted(), parked(ParkReason.CAPTCHA), failed(adapter=None)]
    h.executor.queue(*outcomes)
    for n in range(len(outcomes)):
        opp = await h.eligible(_posting(sample_posting, n))
        h.script_good_run()
        await JobWorkflow(services).run(ASHA, opp.id)
    # The CAPTCHA park says nothing about the adapter; an unnamed adapter is counted
    # under its portal.
    assert health.results == [
        (ASHA, "greenhouse", False, "testbed"),
        (ASHA, "portal:testbed", True, "testbed"),
        (ASHA, "portal:testbed", False, "testbed"),
    ]


async def test_repeated_adapter_failures_hold_only_their_portal(
    h: Harness, sample_posting: JobPosting, db: Database
) -> None:
    """Three failures of one adapter in a row (across jobs) mark it degraded and hold
    its portal's jobs, not all of apply (R4, H7 as changed on 4 December 2026); the
    member is notified once."""
    config = h.config.model_copy(update={"caps": CapsConfig(adapter_failures_before_pause=3)})
    configs = StaticConfigProvider([config])
    policy = SqlPolicyService(db, configs, clock=h.clock, notifier=h.notifier)
    auto = AutoPause(policy, db, configs, clock=h.clock)
    services = replace(h.services(), policy=policy, adapter_health=auto)
    workflow = JobWorkflow(services)
    ok = submitted().model_copy(update={"adapter": "greenhouse"})
    h.executor.queue(failed(), failed(), ok, failed(), failed(), failed(), failed())

    reports: list[JobRunStatus] = []
    for n in range(7):
        opp = await h.eligible(_posting(sample_posting, n))
        h.script_good_run()
        reports.append((await workflow.run(ASHA, opp.id)).status)
        if n == 1:
            # Two failures, then a success: the count starts again (R4).
            assert await auto.adapter_status("greenhouse") == "ok"

    assert reports == [
        JobRunStatus.FAILED,
        JobRunStatus.FAILED,
        JobRunStatus.SUBMITTED,
        JobRunStatus.FAILED,
        JobRunStatus.FAILED,
        JobRunStatus.FAILED,
        JobRunStatus.FAILED,  # a fourth failure extends the hold, no second alert
    ]
    assert await policy.paused_reason(ASHA, ModuleName.APPLY) is None
    assert await auto.adapter_status("greenhouse") == "degraded"
    assert await auto.degraded_portals() == {"testbed"}
    held = [n for n in h.notifier.sent if "holding" in n.title]
    assert len(held) == 1
    assert "testbed" in held[0].title
    assert "greenhouse" in held[0].body


async def test_a_held_portal_gets_one_job_a_run(h: Harness, sample_posting: JobPosting) -> None:
    """Selection: other portals fill the run, a held portal sends one job to test it."""
    health = RecordingHealth(degraded={"testbed"})
    services = replace(h.services(), adapter_health=health)
    held = [await h.eligible(_posting(sample_posting, n)) for n in range(3)]
    other: list[Opportunity] = []
    for n in range(3, 5):
        posting = _posting(sample_posting, n)
        route = posting.apply_route.model_copy(update={"portal": PortalKind.GREENHOUSE})
        other.append(await h.eligible(posting.model_copy(update={"apply_route": route})))

    due = await due_opportunities(services, ASHA, 10)
    portals = sorted(o.posting.apply_route.portal.value for o in due)
    assert portals == ["greenhouse", "greenhouse", "testbed"]
    assert {o.id for o in other} <= {o.id for o in due}
    assert len({o.id for o in held} & {o.id for o in due}) == 1

    health.degraded.clear()  # the test job went through: the hold lifts
    assert len(await due_opportunities(services, ASHA, 10)) == 5


def test_run_now_keeps_one_job_of_a_held_portal(sample_posting: JobPosting) -> None:
    """The console's Run now skips the cap and pacing, but not the hold (R4)."""
    opps = [
        Opportunity.model_construct(id=f"opp-{n}", posting=_posting(sample_posting, n))
        for n in range(3)
    ]
    assert one_per_held_portal(opps, frozenset({"testbed"})) == opps[:1]
    assert one_per_held_portal(opps, frozenset({"workday"})) == opps


async def test_a_run_the_kill_switch_cut_short_is_stopped_not_a_failure(
    h: Harness, sample_posting: JobPosting
) -> None:
    """H7: the kill switch killed the model run, so the apply step ended FAILED. That is
    a stop, not a failure of the adapter (R4) or of the job (BF9): nothing is counted,
    no backoff, and the job waits as it was."""
    health = RecordingHealth()
    services = replace(h.services(), adapter_health=health)

    async def killed_mid_run(job: ApplyJob) -> ApplyOutcome:
        await h.policy.kill_switch.engage(member_id=ASHA, reason="member pressed stop", actor="x")
        return failed("cancelled: the kill switch stopped this run (H7)", adapter=TIER2_ADAPTER)

    h.executor.queue(killed_mid_run)
    opp = await h.eligible(_posting(sample_posting, 1))
    h.script_good_run()

    report = await JobWorkflow(services).run(ASHA, opp.id)

    assert report.status is JobRunStatus.STOPPED, report.model_dump_json()
    assert health.results == []
    attempt = await services.attempt_ledger().get(ASHA, opp.id)
    assert attempt.apply_started_at is None  # no BF2 re-check park on the next run
    assert attempt.due(h.clock())  # no BF9 backoff
