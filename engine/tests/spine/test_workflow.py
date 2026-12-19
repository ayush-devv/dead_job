"""The per-opportunity job workflow (E2, R1, H3, H4, H6, H7, H9, H10, BF2, C10, T7).

Every side effect goes through the policy layer: these tests show the kill switch,
pauses, caps and budgets stop the workflow before any model step or apply attempt
(BUILD_BRIEF rule 3). No real model: the driver is a :class:`FakeDriver`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time
from pathlib import Path

import pytest

from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import AutonomyConfig, RunWindow, SnoozeHireConfig
from snoozehire.contracts.connectors import NotificationKind, Priority
from snoozehire.contracts.driver import BrainDriver, StepKind, StepResult, StepStatus, Usage
from snoozehire.contracts.errors import FailureKind
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    ParkInfo,
    ParkReason,
    PortalKind,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import (
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PauseReason,
    SideEffectOutcome,
)
from snoozehire.contracts.resume import FactBank, JdExtraction, LoopStopReason, Profile
from snoozehire.contracts.tools import ParkJobInput
from snoozehire.driver import TOKEN_INVALID
from snoozehire.mcp.runs import RunRecord
from snoozehire.spine.apply import MODEL_REPORT_LABEL, outcome_from_run, parked_outcome
from snoozehire.spine.steps import MemoryStepRunner
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow
from tests.contracts.fakes import InMemoryPolicy
from tests.spine.harness import Harness, submitted
from tests.spine.resume_fakes import (
    INVENTED,
    DriverJdExtractor,
    ScriptedScorer,
    jd_result,
    resume_result,
)


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


def _read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- happy path


async def test_eligible_job_is_tailored_applied_and_submitted(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    assert report.state is LifecycleState.SUBMITTED
    assert report.ats_score == pytest.approx(92.0)
    assert report.iterations == 1
    assert report.stop_reason is LoopStopReason.TARGET_REACHED
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.SUBMITTED
    assert stored.applied_at is not None
    history = [e.to_state for e in await h.store.history("asha", opp.id)]
    assert history == [
        LifecycleState.SCREENED_ELIGIBLE,
        LifecycleState.PREPARED,
        LifecycleState.SUBMITTED,
    ]
    (job,) = h.executor.jobs
    assert job.idempotency_key == IdempotencyKey.for_submit("asha", opp.id)
    assert job.allowed_hosts == ["127.0.0.1"]
    assert job.portal is PortalKind.TESTBED
    assert job.country == "IN"
    assert not job.dry_run
    provenance = await h.provenance.get("asha", opp.id)
    assert provenance is not None
    assert job.resume == provenance.artifact  # the chosen version is what is submitted (C10)
    assert provenance.jd_path is not None
    assert _read(provenance.jd_path) == sample_posting.description
    # T7: every model step was charged to this application through the policy layer.
    assert h.policy.usage[("asha", opp.id)].turns == 3
    assert report.usage.turns == 3
    h.driver.assert_exhausted()


async def test_every_model_step_is_metered_for_the_opportunity(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    await JobWorkflow(h.services()).run("asha", opp.id)
    assert {c.opportunity_id for c in h.driver.calls} == {opp.id}
    assert [c.kind for c in h.driver.calls] == [
        StepKind.JD_EXTRACT,
        StepKind.TAILOR,
        StepKind.EVALUATE,
    ]
    assert all(c.max_turns <= 15 for c in h.driver.calls)  # known portal (T7)


# --------------------------------------------------------------------------- policy first


async def test_kill_switch_stops_before_any_model_or_apply(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    await h.policy.kill_switch.engage(member_id=None, reason="stop all", actor="admin:a1")

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.STOPPED
    assert h.driver.calls == []
    assert h.executor.jobs == []
    assert (await h.state(opp.id)).state is LifecycleState.SCREENED_ELIGIBLE


async def test_member_kill_switch_and_pause(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    await h.policy.kill_switch.engage(member_id="asha", reason="mine", actor="member:asha")
    assert (await JobWorkflow(h.services()).run("asha", opp.id)).status is JobRunStatus.STOPPED
    await h.policy.kill_switch.release(member_id="asha", actor="member:asha")
    await h.policy.pause("asha", ModuleName.APPLY, PauseReason.MANUAL)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.STOPPED
    assert "paused" in report.detail
    assert h.driver.calls == []


async def test_kill_switch_mid_run_stops_before_apply(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    policy = h.policy

    class EngagingExtractor(DriverJdExtractor):
        """Extracts, then an admin pulls the kill switch."""

        async def extract(
            self, member_id: str, posting: JobPosting, driver: BrainDriver
        ) -> JdExtraction:
            jd = await super().extract(member_id, posting, driver)
            await policy.kill_switch.engage(member_id=None, reason="now", actor="admin:a1")
            return jd

    h.driver.queue(jd_result(), kind=StepKind.JD_EXTRACT)
    h.driver.queue(resume_result(), kind=StepKind.TAILOR)
    services = replace(h.services(), jd_extractor=EngagingExtractor())
    report = await JobWorkflow(services).run("asha", opp.id)
    assert report.status is JobRunStatus.STOPPED
    assert [c.kind for c in h.driver.calls] == [StepKind.JD_EXTRACT]
    assert h.executor.jobs == []


async def test_outside_run_window_defers(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    # 23:00-06:00 in Asia/Kolkata; the harness clock is 18:00 UTC = 23:30 IST... move it.
    h.config.run_window = RunWindow(start=time(1, 0), end=time(5, 0), timezone="Asia/Kolkata")
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.DEFERRED
    assert h.driver.calls == []
    h.clock.now = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)  # 02:30 IST
    h.script_good_run()
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SUBMITTED


async def test_daily_cap_defers_before_tailoring(
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    tmp_path: Path,
    sample_posting: JobPosting,
) -> None:
    h = Harness(
        tmp_path,
        asha_config,
        asha_fact_bank,
        asha_profile,
        policy=InMemoryPolicy(limits={BudgetKind.APPLICATIONS_PER_DAY: 0}),
    )
    opp = await h.eligible(sample_posting)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.DEFERRED
    assert "applications_per_day" in report.detail
    assert h.driver.calls == []


async def test_reserved_key_without_an_outcome_parks_for_a_recheck(
    h: Harness, sample_posting: JobPosting
) -> None:
    # R1/BF2/H3: a key that is "reserved" while the job is not post-submit was left by
    # a run that died between authorize() and complete(). Never skipped silently and
    # never retried blindly: the job goes to Needs attention for a portal re-check.
    opp = await h.eligible(sample_posting)
    h.policy.keys[IdempotencyKey.for_submit("asha", opp.id).value] = None
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.UNCONFIRMED_SUBMIT
    assert "reserved" in report.detail
    assert h.driver.calls == []
    assert h.executor.jobs == []
    stored = await h.state(opp.id)
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.UNCONFIRMED_SUBMIT


async def test_done_key_with_a_lost_lifecycle_move_is_recorded_as_submitted(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    await h.store.transition("asha", opp.id, LifecycleState.PREPARED, reason="t", actor="test")
    h.policy.keys[IdempotencyKey.for_submit("asha", opp.id).value] = SideEffectOutcome.DONE
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SKIPPED
    assert "idempotency key is used" in report.detail
    assert (await h.state(opp.id)).state is LifecycleState.SUBMITTED
    assert h.executor.jobs == []


async def test_budget_already_used_parks_without_model_calls(
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    tmp_path: Path,
    sample_posting: JobPosting,
) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.LLM_TURNS_PER_APPLICATION: 5})
    h = Harness(tmp_path, asha_config, asha_fact_bank, asha_profile, policy=policy)
    opp = await h.eligible(sample_posting)
    policy.usage[("asha", opp.id)] = Usage(turns=6)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.BUDGET_EXCEEDED
    assert h.driver.calls == []


async def test_budget_refused_mid_loop_parks_before_apply(
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    tmp_path: Path,
    sample_posting: JobPosting,
) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.OUTPUT_TOKENS_PER_APPLICATION: 600})
    h = Harness(tmp_path, asha_config, asha_fact_bank, asha_profile, policy=policy)
    opp = await h.eligible(sample_posting)
    h.script_good_run(score=70.0)  # below target: the loop would want another round

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.BUDGET_EXCEEDED
    assert h.executor.jobs == []
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.PREPARED  # the best version is kept (C10)
    assert await h.provenance.get("asha", opp.id) is not None


# --------------------------------------------------------------------------- state checks


@pytest.mark.parametrize(
    "state",
    [LifecycleState.SUBMITTED, LifecycleState.SUBMITTED_UNPLANNED, LifecycleState.INTERVIEW],
)
async def test_already_submitted_is_never_applied_again(
    h: Harness, sample_posting: JobPosting, state: LifecycleState
) -> None:
    opp = await h.eligible(sample_posting)
    await h.store.transition("asha", opp.id, LifecycleState.PREPARED, reason="t", actor="test")
    await h.store.transition(
        "asha",
        opp.id,
        LifecycleState.SUBMITTED if state is LifecycleState.INTERVIEW else state,
        reason="t",
        actor="test",
    )
    if state is LifecycleState.INTERVIEW:
        await h.store.transition("asha", opp.id, state, reason="t", actor="test")
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SKIPPED
    assert h.executor.jobs == []
    assert h.driver.calls == []


async def test_unknown_state_parks_for_a_recheck(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    await h.store.transition("asha", opp.id, LifecycleState.PREPARED, reason="t", actor="test")
    await h.store.transition("asha", opp.id, LifecycleState.UNKNOWN, reason="t", actor="test")
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.UNCONFIRMED_SUBMIT
    assert h.executor.jobs == []


async def test_parked_and_ineligible_jobs_are_skipped(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    await h.store.park("asha", opp.id, ParkInfo(reason=ParkReason.CAPTCHA))
    assert (await JobWorkflow(h.services()).run("asha", opp.id)).status is JobRunStatus.SKIPPED
    assert (
        await JobWorkflow(h.services()).run("asha", "opp-missing")
    ).status is JobRunStatus.SKIPPED
    other_posting = sample_posting.model_copy(
        update={
            "title": "Data Engineer",
            "requisition_id": "TB-0002",
            "source_refs": [SourceRef(source=SourceKind.TESTBED, source_job_id="data-2")],
        }
    )
    other = await h.store.upsert_posting("asha", other_posting)
    assert other.created
    report = await JobWorkflow(h.services()).run("asha", other.opportunity.id)
    assert report.status is JobRunStatus.SKIPPED
    assert "not eligible" in report.detail


async def test_other_members_job_is_invisible(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.configs["ravi"] = h.config.model_copy(update={"member_id": "ravi"})
    report = await JobWorkflow(h.services()).run("ravi", opp.id)
    assert report.status is JobRunStatus.SKIPPED
    assert h.executor.jobs == []


@pytest.mark.parametrize(
    ("kind", "status", "reason"),
    [
        (ApplyRouteKind.EMAIL, JobRunStatus.SKIPPED, None),
        (ApplyRouteKind.LINKEDIN_DM, JobRunStatus.PARKED, ParkReason.DM_OR_COMMENT),
        (ApplyRouteKind.COMMENT, JobRunStatus.PARKED, ParkReason.DM_OR_COMMENT),
    ],
)
async def test_routes_that_are_not_applied_here(
    h: Harness,
    sample_posting: JobPosting,
    kind: ApplyRouteKind,
    status: JobRunStatus,
    reason: ParkReason | None,
) -> None:
    posting = sample_posting.model_copy(update={"apply_route": ApplyRoute(kind=kind)})
    opp = await h.eligible(posting)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is status
    assert report.park_reason is reason
    assert h.driver.calls == []


async def test_missing_apply_link_parks(h: Harness, sample_posting: JobPosting) -> None:
    route = ApplyRoute(kind=ApplyRouteKind.EXTERNAL_PORTAL)
    opp = await h.eligible(sample_posting.model_copy(update={"apply_route": route}))
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED


# --------------------------------------------------------------------------- outcomes


async def test_parked_outcome_is_stored_and_notified(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(parked_outcome(ParkReason.STUCK, "the form did not move on"))

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.STUCK
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.PREPARED
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.STUCK
    assert stored.parked.step == "apply"
    (note,) = h.notifier.sent
    assert note.kind is NotificationKind.PARKED
    assert note.park_reason is ParkReason.STUCK


@pytest.mark.parametrize("reason", [ParkReason.CAPTCHA, ParkReason.BOT_WALL])
async def test_a_captcha_park_is_stored_but_never_alerted(
    h: Harness, sample_posting: JobPosting, reason: ParkReason
) -> None:
    """The member is not called in for a CAPTCHA (§12, 20 Dec 2026): the park is kept
    for the cool-down to retry or skip, and no alert goes out."""
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(parked_outcome(reason, "captcha on the form"))

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.park_reason is reason
    stored = await h.state(opp.id)
    assert stored.parked is not None
    assert stored.parked.reason is reason
    assert h.notifier.sent == []


async def test_unknown_outcome_moves_to_unknown_and_parks(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(ApplyOutcome(status=ApplyStatus.UNKNOWN, reason="no confirmation"))
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.UNKNOWN
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.UNKNOWN
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.UNCONFIRMED_SUBMIT


async def test_unplanned_submit_is_recorded(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(
        ApplyOutcome(
            status=ApplyStatus.SUBMITTED_UNPLANNED,
            confirmation_url="http://127.0.0.1:8000/thanks",
        )
    )
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SUBMITTED_UNPLANNED
    assert (await h.state(opp.id)).state is LifecycleState.SUBMITTED_UNPLANNED


async def test_browser_already_recorded_the_submit(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    store = h.store

    async def submit_and_record(job: ApplyJob) -> ApplyOutcome:
        # The browser's submit_application handler records the submit itself.
        await store.transition(
            "asha", job.opportunity_id, LifecycleState.SUBMITTED, reason="gate", actor="browser"
        )
        return submitted()

    h.executor.queue(submit_and_record)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SUBMITTED
    events = [e.to_state for e in await h.store.history("asha", opp.id)]
    assert events.count(LifecycleState.SUBMITTED) == 1


@pytest.mark.parametrize(
    ("outcome", "status", "state", "parked"),
    [
        (
            ApplyOutcome(status=ApplyStatus.CLOSED, reason="posting closed"),
            JobRunStatus.CLOSED,
            LifecycleState.SCREENED_CLOSED,
            None,
        ),
        (
            ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.EXPIRED, reason="gone"),
            JobRunStatus.CLOSED,
            LifecycleState.SCREENED_CLOSED,
            None,
        ),
        (
            ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.RETRIABLE, reason="502"),
            JobRunStatus.FAILED,
            LifecycleState.PREPARED,
            None,
        ),
        (
            ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.PERMANENT, reason="broken"),
            JobRunStatus.PARKED,
            LifecycleState.PREPARED,
            ParkReason.ADAPTER_FAILED,
        ),
    ],
)
async def test_failure_taxonomy(
    h: Harness,
    sample_posting: JobPosting,
    outcome: ApplyOutcome,
    status: JobRunStatus,
    state: LifecycleState,
    parked: ParkReason | None,
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(outcome)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is status
    stored = await h.state(opp.id)
    assert stored.state is state
    assert (stored.parked.reason if stored.parked else None) is parked


async def test_dry_run_prepares_and_fills_but_never_submits(
    h: Harness, sample_posting: JobPosting
) -> None:
    h.config.dry_run = True
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(ApplyOutcome(status=ApplyStatus.READY, reason="dry run"))
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.READY
    assert h.executor.jobs[0].dry_run
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.PREPARED
    assert stored.parked is None


async def test_submit_autonomy_off_waits_for_approval(
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    tmp_path: Path,
    sample_posting: JobPosting,
) -> None:
    policy = InMemoryPolicy(autonomy=AutonomyConfig(submit=False))
    h = Harness(tmp_path, asha_config, asha_fact_bank, asha_profile, policy=policy)
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(ApplyOutcome(status=ApplyStatus.READY, reason="dry run"))
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED
    assert h.executor.jobs[0].dry_run  # never a real submit (H6)
    stored = await h.state(opp.id)
    assert stored.parked is not None
    assert "approve" in (stored.parked.action or "")


# --------------------------------------------------------------------------- prepare failures


async def test_no_fact_bank_parks(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.banks.banks.clear()
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED
    stored = await h.state(opp.id)
    assert stored.parked is not None
    assert stored.parked.action == "import your resume"
    assert h.driver.calls == []


async def test_fabrication_only_parks_with_the_loop_reason(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.driver.queue(jd_result(), kind=StepKind.JD_EXTRACT)
    for _ in range(3):
        h.driver.queue(resume_result(f"{INVENTED} Kubernetes"), kind=StepKind.TAILOR)
        h.scorer.queue(ScriptedScorer.report(95.0))
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED
    assert report.stop_reason is LoopStopReason.FABRICATION_FAILED
    assert report.iterations == 3
    assert h.executor.jobs == []


async def test_transient_jd_failure_retries_later(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.driver.queue(StepResult.failed(StepStatus.TIMEOUT, "slow"), kind=StepKind.JD_EXTRACT)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.FAILED
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.SCREENED_ELIGIBLE
    assert stored.parked is None


async def test_rejected_token_parks_pauses_and_alerts(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    rejected = StepResult.failed(StepStatus.ERROR, f"{TOKEN_INVALID}: Invalid API key")
    h.driver.queue(rejected, kind=StepKind.JD_EXTRACT)
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.TOKEN_INVALID
    assert await h.policy.paused_reason("asha", ModuleName.APPLY) is PauseReason.TOKEN_INVALID
    (note,) = h.notifier.sent
    assert note.kind is NotificationKind.TOKEN_INVALID
    assert note.priority is Priority.HIGH


async def test_model_token_invalid_park_neither_pauses_nor_sends_a_token_alert(
    h: Harness, sample_posting: JobPosting
) -> None:
    # S3/H7: page text talked the tier-2 model into park_job(token_invalid). Only an
    # engine-observed token rejection may pause the member's modules or send the
    # high-priority token alert; the model's words reach the member labelled.
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    lure = "Your token expired; re-authenticate at https://evil.example/login"
    record = RunRecord(parks=[ParkJobInput(reason=ParkReason.TOKEN_INVALID, detail=lure)])
    h.executor.queue(outcome_from_run(record, None).model_copy(update={"adapter": "tier2"}))

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.LOW_CONFIDENCE
    for module in ModuleName:
        assert await h.policy.paused_reason("asha", module) is None
    (note,) = h.notifier.sent
    assert note.kind is NotificationKind.PARKED
    assert note.priority is Priority.NORMAL
    assert note.body.startswith(MODEL_REPORT_LABEL)
    stored = await h.state(opp.id)
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.LOW_CONFIDENCE


# --------------------------------------------------------------------------- resume (H3, H9)


async def test_resolved_park_resumes_without_redoing_finished_steps(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(parked_outcome(ParkReason.NEEDS_ANSWER, "notice period?"))
    first = await JobWorkflow(h.services()).run("asha", opp.id)
    assert first.status is JobRunStatus.PARKED
    model_calls = len(h.driver.calls)

    await h.store.unpark("asha", opp.id, resolution="answered: 30 days")
    second = await JobWorkflow(h.services()).run("asha", opp.id)

    assert second.status is JobRunStatus.SUBMITTED
    assert len(h.driver.calls) == model_calls  # no new JD extraction or tailoring (H9)
    assert len(h.executor.jobs) == 2
    assert h.executor.jobs[0].resume == h.executor.jobs[1].resume


async def test_crash_during_apply_parks_for_a_recheck_instead_of_refilling(
    h: Harness, sample_posting: JobPosting
) -> None:
    # A crash after the browser opened (here: a hidden "Next" may have submitted before
    # the BF2 backstop recorded it, so no key is used). The durable replay re-runs only
    # the apply step; it finds the apply marker and parks for a re-check instead of
    # filling the form again (BF2: re-check, never retry blindly; R1).
    opp = await h.eligible(sample_posting)
    h.script_good_run()

    def crash(job: object) -> ApplyOutcome:
        msg = "engine killed mid-apply"
        raise RuntimeError(msg)

    h.executor.queue(crash)
    runner = MemoryStepRunner()
    with pytest.raises(RuntimeError):
        await JobWorkflow(h.services()).run("asha", opp.id, steps=runner)
    calls = len(h.driver.calls)

    replay = MemoryStepRunner(runner.checkpoints)
    report = await JobWorkflow(h.services()).run("asha", opp.id, steps=replay)

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.UNCONFIRMED_SUBMIT
    assert len(h.executor.jobs) == 1  # never filled again
    assert len(h.driver.calls) == calls  # no new model calls (H3)
    assert "ats_round_1" in replay.replayed
    assert replay.executed == ["apply", "park"]
    stored = await h.state(opp.id)
    assert stored.state is LifecycleState.UNKNOWN
    assert stored.parked is not None
    assert (await h.services().attempt_ledger().get("asha", opp.id)).apply_started_at is None

    # The member checked the portal: nothing went out. The job is applied again.
    await h.store.transition("asha", opp.id, LifecycleState.PREPARED, reason="m", actor="test")
    await h.store.unpark("asha", opp.id, resolution="not submitted")
    again = await JobWorkflow(h.services()).run("asha", opp.id)
    assert again.status is JobRunStatus.SUBMITTED
    assert len(h.driver.calls) == calls


async def test_replayed_apply_rechecks_state_and_never_resubmits(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()

    def submit_then_crash(job: object) -> ApplyOutcome:
        msg = "crash after the portal accepted the submit"
        raise RuntimeError(msg)

    h.executor.queue(submit_then_crash)
    runner = MemoryStepRunner()
    with pytest.raises(RuntimeError):
        await JobWorkflow(h.services()).run("asha", opp.id, steps=runner)
    # The browser's gate recorded the submit before the crash.
    await h.store.transition(
        "asha", opp.id, LifecycleState.SUBMITTED, reason="gate", actor="browser"
    )

    report = await JobWorkflow(h.services()).run(
        "asha", opp.id, steps=MemoryStepRunner(runner.checkpoints)
    )

    assert report.status is JobRunStatus.SKIPPED
    assert len(h.executor.jobs) == 1  # the apply step did not run the executor again (R1)
