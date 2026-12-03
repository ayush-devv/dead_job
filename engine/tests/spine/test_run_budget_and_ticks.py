"""Per-run token budget stop (T4, H7) and the scheduled tick logic (H1, H10)."""

from __future__ import annotations

from datetime import UTC, datetime, time
from pathlib import Path

import pytest

from snoozehire.contracts.config import RunWindow, SnoozeHireConfig
from snoozehire.contracts.driver import StepKind, StepResult, Usage
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    ParkInfo,
    ParkReason,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason
from snoozehire.contracts.resume import FactBank, JdExtraction, Profile
from snoozehire.mail.imap import MailUnreachable
from snoozehire.spine.lanes import Lane
from snoozehire.spine.runtime import JobTicket, ScheduledModule, Ticker, run_id_for
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow
from tests.contracts.fakes import InMemoryPolicy
from tests.spine.harness import Harness


def _jd(input_tokens: int) -> StepResult:
    jd = JdExtraction(title="Backend Engineer II", company="Acme Careers Testbed")
    return StepResult.ok(jd, usage=Usage(turns=1, input_tokens=input_tokens))


def _second(posting: JobPosting) -> JobPosting:
    return posting.model_copy(
        update={
            "title": "Platform Engineer",
            "requisition_id": "TB-0009",
            "source_refs": [SourceRef(source=SourceKind.TESTBED, source_job_id="platform-9")],
        }
    )


async def test_run_budget_stop_pauses_the_run_without_parking_jobs(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.INPUT_TOKENS_PER_RUN: 4000})
    h = Harness(tmp_path, asha_config, asha_fact_bank, asha_profile, policy=policy)
    first = await h.eligible(sample_posting)
    second = await h.eligible(_second(sample_posting))
    h.driver.queue(_jd(5000), kind=StepKind.JD_EXTRACT)
    run_id = run_id_for("asha", ScheduledModule.APPLY, datetime(2026, 11, 30, 17, 30, tzinfo=UTC))

    report_1 = await JobWorkflow(h.services()).run("asha", first.id, run_id=run_id)
    report_2 = await JobWorkflow(h.services()).run("asha", second.id, run_id=run_id)

    assert report_1.status is JobRunStatus.STOPPED
    assert await policy.paused_reason("asha", ModuleName.APPLY) is PauseReason.BUDGET_STOP
    assert [c.kind for c in h.driver.calls] == [StepKind.JD_EXTRACT]  # one step, then stop
    stored = await h.state(first.id)
    assert stored.state is LifecycleState.SCREENED_ELIGIBLE
    assert stored.parked is None  # the job is fine; the run budget stopped (T4)
    assert report_2.status is JobRunStatus.STOPPED
    assert len(h.driver.calls) == 1  # the second job never reached the model


async def test_jobs_outside_a_run_are_not_charged_to_one(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.INPUT_TOKENS_PER_RUN: 1})
    h = Harness(tmp_path, asha_config, asha_fact_bank, asha_profile, policy=policy)
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    report = await JobWorkflow(h.services()).run("asha", opp.id)
    assert report.status is JobRunStatus.SUBMITTED


# --------------------------------------------------------------------------- ticker


class RecordingSubmit:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def __call__(
        self, member_id: str, opportunity_id: str, *, run_id: str | None = None
    ) -> JobTicket:
        self.calls.append((member_id, opportunity_id, run_id))
        return JobTicket(
            workflow_id=f"job:{member_id}:{opportunity_id}:t",
            member_id=member_id,
            opportunity_id=opportunity_id,
            lane=Lane.PORTAL,
        )


@pytest.fixture
def h(
    tmp_path: Path, asha_config: SnoozeHireConfig, asha_fact_bank: FactBank, asha_profile: Profile
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


async def test_apply_tick_submits_due_jobs_with_one_run_id(
    h: Harness, sample_posting: JobPosting
) -> None:
    first = await h.eligible(sample_posting)
    second = await h.eligible(_second(sample_posting))
    submit = RecordingSubmit()
    at = datetime(2026, 11, 30, 17, 30, tzinfo=UTC)

    report = await Ticker(h.services(), submit).tick("asha", ScheduledModule.APPLY, at)

    assert report.status == "ran"
    assert [c[1] for c in submit.calls] == [second.id, first.id]  # newest first
    assert {c[2] for c in submit.calls} == {"asha:apply:20261130T173000"}


async def test_apply_tick_respects_the_daily_cap_and_parks(
    h: Harness, sample_posting: JobPosting
) -> None:
    h.config.caps.applications_per_day = 1
    await h.eligible(sample_posting)
    parked = await h.eligible(_second(sample_posting))
    await h.store.park("asha", parked.id, ParkInfo(reason=ParkReason.CAPTCHA))
    submit = RecordingSubmit()
    await Ticker(h.services(), submit).tick("asha", ScheduledModule.APPLY, datetime.now(UTC))
    assert len(submit.calls) == 1


async def test_ticks_stop_for_kill_switch_pause_and_window(
    h: Harness, sample_posting: JobPosting
) -> None:
    await h.eligible(sample_posting)
    submit = RecordingSubmit()
    ticker = Ticker(h.services(), submit)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    await h.policy.pause("asha", ModuleName.APPLY, PauseReason.MANUAL)
    assert (await ticker.tick("asha", ScheduledModule.APPLY, now)).status == "stopped"
    await h.policy.resume("asha", ModuleName.APPLY)

    # The harness clock reads 23:30 in Asia/Kolkata: outside 01:00-05:00.
    h.config.run_window = RunWindow(start=time(1, 0), end=time(5, 0), timezone="Asia/Kolkata")
    assert (await ticker.tick("asha", ScheduledModule.APPLY, now)).status == "deferred"
    h.config.run_window = None

    await h.policy.kill_switch.engage(member_id="asha", reason="x", actor="member:asha")
    assert (await ticker.tick("asha", ScheduledModule.APPLY, now)).status == "stopped"
    assert submit.calls == []


async def test_module_pause_maps_to_its_module(h: Harness) -> None:
    ran: list[str] = []

    async def monitor(member_id: str, scheduled_at: datetime) -> dict[str, int]:
        ran.append(member_id)
        return {"events": 0}

    ticker = Ticker(h.services(), RecordingSubmit(), {ScheduledModule.MAIL_MONITOR: monitor})
    await h.policy.pause("asha", ModuleName.MONITOR, PauseReason.MANUAL)
    now = datetime.now(UTC)
    assert (await ticker.tick("asha", ScheduledModule.MAIL_MONITOR, now)).status == "stopped"
    await h.policy.resume("asha", ModuleName.MONITOR)
    assert (await ticker.tick("asha", ScheduledModule.MAIL_MONITOR, now)).status == "ran"
    assert ran == ["asha"]


async def test_offline_and_nothing_to_do_are_skips_not_failures(h: Harness) -> None:
    """Seen live: a third of the mail checks were logged "failed" while the laptop was
    offline, and a collector with no post search was logged "finished" though it never
    read a post. Both are skips now, with the reason."""

    async def offline(member_id: str, scheduled_at: datetime) -> dict[str, int]:
        raise MailUnreachable("imap connect to imap.example failed: gaierror")

    async def idle(member_id: str, scheduled_at: datetime) -> None:
        return None

    ticker = Ticker(
        h.services(),
        RecordingSubmit(),
        {ScheduledModule.MAIL_MONITOR: offline, ScheduledModule.COLLECTOR: idle},
    )
    now = datetime.now(UTC)
    mail = await ticker.tick("asha", ScheduledModule.MAIL_MONITOR, now)
    assert (mail.status, mail.detail) == ("skipped", "mail_unreachable")
    collector = await ticker.tick("asha", ScheduledModule.COLLECTOR, now)
    assert (collector.status, collector.detail) == ("skipped", "nothing to do")


class _Found:
    """A search report: how many new jobs passed screening."""

    def __init__(self, eligible: int) -> None:
        self.eligible = eligible


async def test_a_search_that_finds_eligible_jobs_starts_applying_at_once(
    h: Harness, sample_posting: JobPosting
) -> None:
    """Early applicants are read first: a fresh-jobs run that found eligible jobs starts
    the apply run right away (newest first), instead of waiting for the night."""
    first = await h.eligible(sample_posting)
    second = await h.eligible(_second(sample_posting))
    found = {"n": 0}

    async def fresh(member_id: str, scheduled_at: datetime) -> _Found:
        return _Found(found["n"])

    submit = RecordingSubmit()
    ticker = Ticker(h.services(), submit, {ScheduledModule.FRESH_JOBS: fresh})
    at = datetime(2026, 12, 3, 6, 30, tzinfo=UTC)

    assert (await ticker.tick("asha", ScheduledModule.FRESH_JOBS, at)).status == "ran"
    assert submit.calls == []  # nothing new was eligible: no apply run

    found["n"] = 2
    await ticker.tick("asha", ScheduledModule.FRESH_JOBS, at)
    assert [c[1] for c in submit.calls] == [second.id, first.id]
    assert {c[2] for c in submit.calls} == {run_id_for("asha", ScheduledModule.APPLY, at)}


async def test_no_apply_after_finding_while_applying_is_paused_or_stopped(
    h: Harness, sample_posting: JobPosting
) -> None:
    await h.eligible(sample_posting)

    async def fresh(member_id: str, scheduled_at: datetime) -> _Found:
        return _Found(1)

    submit = RecordingSubmit()
    ticker = Ticker(h.services(), submit, {ScheduledModule.FRESH_JOBS: fresh})
    now = datetime.now(UTC)
    await h.policy.pause("asha", ModuleName.APPLY, PauseReason.MANUAL)
    assert (await ticker.tick("asha", ScheduledModule.FRESH_JOBS, now)).status == "ran"
    assert submit.calls == []  # the search ran; applying stayed paused
    await h.policy.resume("asha", ModuleName.APPLY)
    await h.policy.kill_switch.engage(member_id="asha", reason="x", actor="member:asha")
    assert (await ticker.tick("asha", ScheduledModule.FRESH_JOBS, now)).status == "stopped"
    assert submit.calls == []


async def test_a_deferring_runtime_gets_the_selected_jobs_back(
    h: Harness, sample_posting: JobPosting
) -> None:
    """DBOS runs a tick as a step and may not enqueue inside it: the ticker hands the
    jobs back for the workflow to enqueue."""
    opp = await h.eligible(sample_posting)

    async def fresh(member_id: str, scheduled_at: datetime) -> _Found:
        return _Found(1)

    submit = RecordingSubmit()
    ticker = Ticker(h.services(), submit, {ScheduledModule.FRESH_JOBS: fresh}, defer_submit=True)
    report = await ticker.tick("asha", ScheduledModule.FRESH_JOBS, datetime.now(UTC))
    assert report.apply_due == [opp.id]
    assert submit.calls == []
