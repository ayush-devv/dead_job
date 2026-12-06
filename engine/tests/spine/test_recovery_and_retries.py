"""Crash recovery of the submit (R1, BF2, H3), the BF6 stale park, BF9 backoff and the
oldest-first due-job selection. No real model: the driver is a :class:`FakeDriver`."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import update

from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.driver import StepKind, StepResult, StepStatus
from snoozehire.contracts.errors import FailureKind, ModulePaused
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    ParkInfo,
    ParkReason,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import (
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PauseReason,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.spine.attempts import RetryPolicy
from snoozehire.spine.runtime import due_opportunities
from snoozehire.spine.steps import MemoryStepRunner
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow
from snoozehire.store.db import Database
from snoozehire.store.models import OpportunityRow
from snoozehire.store.opportunities import SqlOpportunityStore
from tests.spine.harness import Harness, submitted

DAILY = ("asha", BudgetKind.APPLICATIONS_PER_DAY, None)


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


def _gate_request(job: ApplyJob) -> SideEffectRequest:
    """What the browser's submit_application authorises right before the click."""
    return SideEffectRequest(
        kind=SideEffectKind.SUBMIT_APPLICATION,
        member_id=job.member_id,
        module=ModuleName.APPLY,
        opportunity_id=job.opportunity_id,
        idempotency_key=job.idempotency_key,
        charges=[BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY)],
        autonomy=AutonomyAction.SUBMIT,
        reason="gated submit",
    )


# --------------------------------------------------------------------------- R1 / BF2 / H3


async def test_crash_between_authorize_and_complete_parks_and_can_be_released(
    h: Harness, sample_posting: JobPosting
) -> None:
    # The process dies after the gate authorised the submit (key "reserved", daily cap
    # charged) and before complete(). Whether or not the portal got it, the next run
    # must not skip the job forever: it goes to Needs attention as an unconfirmed submit.
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    policy = h.policy

    async def authorize_then_die(job: ApplyJob) -> ApplyOutcome:
        await policy.authorize(_gate_request(job))
        msg = "engine killed after the gate authorised the submit"
        raise RuntimeError(msg)

    h.executor.queue(authorize_then_die)
    with pytest.raises(RuntimeError):
        await JobWorkflow(h.services()).run("asha", opp.id)
    key = IdempotencyKey.for_submit("asha", opp.id)
    assert await policy.key_status("asha", key) == "reserved"

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.UNCONFIRMED_SUBMIT
    assert len(h.executor.jobs) == 1
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.UNKNOWN
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.UNCONFIRMED_SUBMIT
    # It no longer takes a daily selection slot.
    assert await due_opportunities(h.services(), "asha", 5) == []

    # The member's "it did not go out" resolution can finish the stuck grant.
    grant = await policy.authorization_for_key("asha", key)
    assert grant is not None
    await policy.complete(grant, SideEffectOutcome.NOT_PERFORMED)
    assert await policy.key_status("asha", key) is None
    assert policy.used[DAILY] == 0  # the cap charge is refunded


async def test_durable_replay_after_the_portal_accepted_never_fills_again(
    h: Harness, sample_posting: JobPosting
) -> None:
    # DBOS recovery replays plan and prepare, then runs apply again. The lifecycle was
    # never moved (the crash came before complete()), so only the key and the apply
    # marker show that a submit may have gone out: no second fill, no second OTP mail.
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    policy = h.policy

    async def accepted_then_die(job: ApplyJob) -> ApplyOutcome:
        await policy.authorize(_gate_request(job))  # ... and the portal accepted it
        msg = "engine killed before complete()"
        raise RuntimeError(msg)

    h.executor.queue(accepted_then_die)
    runner = MemoryStepRunner()
    with pytest.raises(RuntimeError):
        await JobWorkflow(h.services()).run("asha", opp.id, steps=runner)

    replay = MemoryStepRunner(runner.checkpoints)
    report = await JobWorkflow(h.services()).run("asha", opp.id, steps=replay)

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.UNCONFIRMED_SUBMIT
    assert len(h.executor.jobs) == 1
    assert "plan" in replay.replayed
    assert replay.executed == ["apply", "park"]
    assert (await h.state(opp.id)).state is LifecycleState.UNKNOWN


async def test_backstop_key_with_a_lost_move_is_recorded_as_unplanned(
    h: Harness, sample_posting: JobPosting
) -> None:
    # The BF2 backstop consumed the key (record_performed) and the process died before
    # the lifecycle move: the engine saw the confirmation, so it records it.
    opp = await h.eligible(sample_posting)
    await h.store.transition("asha", opp.id, LifecycleState.PREPARED, reason="t", actor="test")
    request = _gate_request(
        ApplyJob.model_construct(
            member_id="asha",
            opportunity_id=opp.id,
            idempotency_key=IdempotencyKey.for_submit("asha", opp.id),
        )
    ).model_copy(update={"autonomy": None, "reason": "BF2 backstop: unplanned submit"})
    assert await h.policy.record_performed(request)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SKIPPED
    assert (await h.state(opp.id)).state is LifecycleState.SUBMITTED_UNPLANNED
    assert h.executor.jobs == []


async def _crash_with_page_call(
    h: Harness, opp_id: str, page_call: str | None, *, authorize: bool = False
) -> MemoryStepRunner:
    """Run the job until its executor dies with ``page_call`` in the attempt record
    (``authorize``: after the gate reserved the submit key)."""
    ledger = h.services().attempt_ledger()

    async def crash(job: ApplyJob) -> ApplyOutcome:
        if authorize:
            await h.policy.authorize(_gate_request(job))
        record = await ledger.get("asha", job.opportunity_id)
        await ledger.save(record.model_copy(update={"page_call": page_call}))
        msg = "engine killed mid-apply"
        raise RuntimeError(msg)

    h.executor.queue(crash, submitted())
    runner = MemoryStepRunner()
    with pytest.raises(RuntimeError):
        await JobWorkflow(h.services()).run("asha", opp_id, steps=runner)
    return runner


async def test_an_attempt_interrupted_between_page_calls_is_applied_again(
    h: Harness, sample_posting: JobPosting
) -> None:
    # Seen live: restarts left jobs parked "unconfirmed" that had only typed a Workday
    # sign-in. No page call was in flight and no submit key is reserved: nothing went
    # out, so the replay applies again instead of parking (R1 still holds).
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    runner = await _crash_with_page_call(h, opp.id, "idle")
    calls = len(h.driver.calls)

    replay = MemoryStepRunner(runner.checkpoints)
    report = await JobWorkflow(h.services()).run("asha", opp.id, steps=replay)

    assert report.status is JobRunStatus.SUBMITTED
    assert len(h.executor.jobs) == 2
    assert len(h.driver.calls) == calls  # the prepared resume is reused (H3)
    assert (await h.state(opp.id)).state is LifecycleState.SUBMITTED
    retried = [e.target for e in h.audit.events if e.action == "apply.interrupted.retry"]
    assert retried == [opp.id]
    assert (await h.services().attempt_ledger().get("asha", opp.id)).apply_started_at is None


@pytest.mark.parametrize("page_call", ["busy", None])
async def test_an_attempt_interrupted_during_a_page_call_parks_for_a_recheck(
    h: Harness, sample_posting: JobPosting, page_call: str | None
) -> None:
    # "busy": a page call was in flight (a hidden "Next" may have posted the form before
    # the BF2 backstop ran). None: nothing was recorded (fail closed).
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    runner = await _crash_with_page_call(h, opp.id, page_call)

    report = await JobWorkflow(h.services()).run(
        "asha", opp.id, steps=MemoryStepRunner(runner.checkpoints)
    )

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.UNCONFIRMED_SUBMIT
    assert len(h.executor.jobs) == 1  # never filled again (BF2)
    assert not any(e.action == "apply.interrupted.retry" for e in h.audit.events)


async def test_an_idle_attempt_with_a_reserved_submit_key_still_parks(
    h: Harness, sample_posting: JobPosting
) -> None:
    # The gated Submit reserves its key before the press: a crash before complete()
    # leaves it reserved, and the key decides whatever the page-call marker says (R1).
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    runner = await _crash_with_page_call(h, opp.id, "idle", authorize=True)

    report = await JobWorkflow(h.services()).run(
        "asha", opp.id, steps=MemoryStepRunner(runner.checkpoints)
    )

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.UNCONFIRMED_SUBMIT
    assert len(h.executor.jobs) == 1


async def test_engine_error_mid_apply_needs_no_recheck(
    h: Harness, sample_posting: JobPosting
) -> None:
    # An engine error (here a pause raised by the gated session's guard) surfaces
    # between whole session actions: the marker is cleared and the job is not parked.
    opp = await h.eligible(sample_posting)
    h.script_good_run()

    def paused(job: ApplyJob) -> ApplyOutcome:
        raise ModulePaused(ModuleName.APPLY.value, PauseReason.MANUAL.value)

    h.executor.queue(paused, submitted())
    first = await JobWorkflow(h.services()).run("asha", opp.id)
    assert first.status is JobRunStatus.STOPPED
    assert (await h.services().attempt_ledger().get("asha", opp.id)).apply_started_at is None
    assert (await h.state(opp.id)).parked is None

    second = await JobWorkflow(h.services()).run("asha", opp.id)
    assert second.status is JobRunStatus.SUBMITTED
    assert len(h.executor.jobs) == 2


async def test_apply_marker_is_written_before_the_executor_runs(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    ledger = h.services().attempt_ledger()
    seen: list[bool] = []

    async def look(job: ApplyJob) -> ApplyOutcome:
        seen.append((await ledger.get("asha", job.opportunity_id)).apply_started_at is not None)
        return submitted()

    h.executor.queue(look)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SUBMITTED
    assert seen == [True]
    assert (await ledger.get("asha", opp.id)).apply_started_at is None


# --------------------------------------------------------------------------- BF6 stale park


async def test_session_park_is_cleared_when_the_escalated_run_submits(
    h: Harness, sample_posting: JobPosting
) -> None:
    # The gated session stores its STUCK park as it raises it; the BF6 escalation then
    # submitted. The job must not stay in Needs attention as stuck.
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    store = h.store

    async def stuck_then_submitted(job: ApplyJob) -> ApplyOutcome:
        await store.park("asha", job.opportunity_id, ParkInfo(reason=ParkReason.STUCK))
        return submitted()

    h.executor.queue(stuck_then_submitted)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SUBMITTED
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.SUBMITTED
    assert stored.parked is None


# --------------------------------------------------------------------------- BF9


async def test_retriable_failures_back_off_then_park(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    retriable = ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.RETRIABLE, reason="502")
    h.executor.queue(retriable, retriable, retriable)
    workflow = JobWorkflow(h.services(), retry=RetryPolicy(max_attempts=3))
    ledger = h.services().attempt_ledger()
    start = h.clock.now

    first = await workflow.run("asha", opp.id)
    assert first.status is JobRunStatus.FAILED
    assert "attempt 1 of 3" in first.detail
    record = await ledger.get("asha", opp.id)
    assert record.failures == 1
    assert record.next_attempt_at == start + timedelta(hours=1)
    # Backing off: a scheduled tick does not pick it until the backoff has passed.
    assert await due_opportunities(h.services(), "asha", 5) == []
    h.clock.now = start + timedelta(hours=1)
    assert [o.id for o in await due_opportunities(h.services(), "asha", 5)] == [opp.id]

    second = await workflow.run("asha", opp.id)
    assert second.status is JobRunStatus.FAILED
    record = await ledger.get("asha", opp.id)
    assert record.next_attempt_at == h.clock.now + timedelta(hours=2)  # exponential

    h.clock.now += timedelta(hours=2)
    third = await workflow.run("asha", opp.id)
    assert third.status is JobRunStatus.PARKED
    assert third.park_reason is ParkReason.ADAPTER_FAILED
    assert "retried 3 times" in third.detail
    stored = await h.state(opp.id)
    assert stored.parked is not None
    assert "retried 3 times; last error: 502" in stored.parked.detail
    assert (await ledger.get("asha", opp.id)).failures == 0  # a resume starts afresh
    assert len(h.executor.jobs) == 3
    assert h.notifier.sent  # the member hears about it


async def test_transient_model_failures_count_too(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    slow = StepResult.failed(StepStatus.TIMEOUT, "slow")
    h.driver.queue(slow, slow, kind=StepKind.JD_EXTRACT)
    workflow = JobWorkflow(h.services(), retry=RetryPolicy(max_attempts=2))

    first = await workflow.run("asha", opp.id)
    assert first.status is JobRunStatus.FAILED
    second = await workflow.run("asha", opp.id)
    assert second.status is JobRunStatus.PARKED
    assert second.park_reason is ParkReason.OTHER
    assert "retried 2 times" in second.detail


async def test_success_resets_the_failure_count(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    retriable = ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.RETRIABLE, reason="502")
    h.executor.queue(retriable, submitted())
    workflow = JobWorkflow(h.services())
    await workflow.run("asha", opp.id)
    assert (await h.services().attempt_ledger().get("asha", opp.id)).failures == 1
    assert (await workflow.run("asha", opp.id)).status is JobRunStatus.SUBMITTED
    record = await h.services().attempt_ledger().get("asha", opp.id)
    assert (record.failures, record.next_attempt_at) == (0, None)


# --------------------------------------------------------------------------- selection


def _posting(base: JobPosting, n: int) -> JobPosting:
    return base.model_copy(
        update={
            "title": f"Backend Engineer {n}",
            "requisition_id": f"TB-{n:04d}",
            "source_refs": [SourceRef(source=SourceKind.TESTBED, source_job_id=f"backend-{n}")],
        }
    )


async def test_due_jobs_are_the_newest_beyond_four_times_the_cap(
    h: Harness, sample_posting: JobPosting, sqlite_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database.for_sqlite_file(sqlite_path)
    await db.create_all()
    try:
        store = SqlOpportunityStore(db)
        services = replace(h.services(), store=store)
        cap = 2
        ids: list[str] = []
        for n in range(cap * 4 + 5):  # more eligible jobs than the old 4x-cap window
            created = await store.upsert_posting("asha", _posting(sample_posting, n))
            decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
            await store.record_screening("asha", created.opportunity.id, decision)
            ids.append(created.opportunity.id)
        async with db.transaction() as session:
            for n, opp_id in enumerate(ids):
                await session.execute(
                    update(OpportunityRow)
                    .where(OpportunityRow.id == opp_id)
                    .values(created_at=h.clock.now - timedelta(days=100 - n))
                )
        monkeypatch.setattr("snoozehire.spine.runtime._DUE_PAGE", 3)  # several pages

        # Newest first (early applicants are read first), across every page.
        newest = list(reversed(ids))
        due = await due_opportunities(services, "asha", cap)
        assert [o.id for o in due] == newest[:cap]

        # The newest jobs keep failing: while they back off, the next ones get the slots.
        ledger = services.attempt_ledger()
        for opp_id in newest[:3]:
            record = await ledger.get("asha", opp_id)
            later = h.clock.now + timedelta(hours=1)
            await ledger.save(record.model_copy(update={"failures": 1, "next_attempt_at": later}))
        due = await due_opportunities(services, "asha", cap)
        assert [o.id for o in due] == newest[3 : 3 + cap]
    finally:
        await db.dispose()
