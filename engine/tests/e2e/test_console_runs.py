"""The console's run controller and resume importer on the real engine (H8, H9, ON1,
ON8, BF11, E6).

* "Resume" on a ``needs_answer`` park saves the member's answer to their Q&A bank under
  the parked question, so the next run of the job fills it in and submits once;
* "Run now" dispatches every module through the spine's ticker (kill switch, pause and
  run window checked again) and refuses what cannot run now;
* a background run that fails is logged, audited and alerted, and ``drain`` reports it;
* on the durable spine a resume is queued before it returns, so a failed hand-off
  raises (the console then parks the job again);
* a resume upload becomes a fact bank; an unreadable one is refused and not kept.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from testbed.catalog import Scenario

from snoozehire.app import Engine, EngineRuntime, EngineSettings, build_engine
from snoozehire.app.console import EngineResumeImporter, EngineRunController
from snoozehire.config import StaticConfigProvider
from snoozehire.config.paths import member_dir
from snoozehire.console.ports import RunRefused
from snoozehire.contracts._base import MemberId, OpportunityId, utc_now
from snoozehire.contracts.config import RunWindow
from snoozehire.contracts.connectors import NotificationKind
from snoozehire.contracts.driver import FakeDriver
from snoozehire.contracts.jobs import (
    LifecycleState,
    Opportunity,
    ParkReason,
    ScreeningDecision,
)
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.contracts.resume import ImportFormat
from snoozehire.spine.lanes import Lane
from snoozehire.spine.runtime import JobTicket, ModuleRunner, ScheduledModule
from snoozehire.spine.workflow import JobRunReport, JobRunStatus, JobWorkflow
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.runlog import SqlRunLog
from tests.e2e.conftest import MEMBER, World, asha_config, no_sleep
from tests.outreach.helpers import RecordingNotifier

pytestmark = pytest.mark.e2e

_RESUME = Path(__file__).parents[1] / "fixtures" / "resume" / "asha_test_resume.md"


async def _members() -> list[MemberId]:
    return [MEMBER]


# --------------------------------------------------------------------------- resume (H9)


async def test_answering_a_parked_question_saves_it_and_the_next_run_submits(
    world: World,
) -> None:
    # Asha has no notice period on file, so the questions step cannot be answered.
    await world.engine.profiles.save(
        world.profile.model_copy(
            update={"version": world.profile.version + 1, "notice_period_days": None}
        )
    )
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()
    first = await world.run(opp.id)
    assert first.status is JobRunStatus.PARKED, first.model_dump_json()
    parked = await world.engine.store.get(MEMBER, opp.id)
    assert parked is not None
    assert parked.parked is not None
    assert parked.parked.reason is ParkReason.NEEDS_ANSWER
    assert "notice period" in parked.parked.detail.lower()
    assert world.accepted() == 0

    # What the console's resolve action does: unpark, then hand over with the answer.
    notifier = RecordingNotifier()
    controller = EngineRunController(world.engine, notifier=notifier)
    info = parked.parked
    await world.engine.store.unpark(MEMBER, opp.id, resolution="answered in the console")
    await controller.resume_parked(
        MEMBER,
        opp.id,
        step=info.step,
        inputs={"answer": "30 days", "reason": info.reason.value, "detail": info.detail},
    )

    assert await controller.drain() == []
    entry = world.engine.qa_banks.load(MEMBER).find("Notice period")
    assert entry is not None
    assert entry.answer == "30 days"  # ON8: answered once, saved for next time
    done = await world.engine.store.get(MEMBER, opp.id)
    assert done is not None
    assert done.parked is None
    assert done.state is LifecycleState.SUBMITTED  # the second run got past the question
    assert world.accepted() == 1
    [submission] = world.testbed.state.accepted_submissions()
    application = world.testbed.state.application(submission.application_id)
    assert application is not None
    assert application.answers["notice_period"] == "30 days"
    assert notifier.sent == []


# --------------------------------------------------------------------------- light engine


@dataclass
class _Recorder:
    """A module runner that records its calls."""

    calls: list[tuple[MemberId, str]] = field(default_factory=list[tuple[MemberId, str]])

    def runner(self, module: ScheduledModule) -> ModuleRunner:
        async def run(member_id: MemberId, scheduled_at: datetime) -> dict[str, int]:
            del scheduled_at
            self.calls.append((member_id, module.value))
            return {"events": 0}  # a runner that did its work (None means "nothing to do")

        return run


class _BrokenWorkflow(JobWorkflow):
    async def run(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        steps: object = None,
        run_id: str | None = None,
    ) -> JobRunReport:
        del member_id, opportunity_id, steps, run_id
        msg = "the portal page could not be parsed"
        raise RuntimeError(msg)


@dataclass
class _Light:
    engine: Engine
    configs: StaticConfigProvider
    notifier: RecordingNotifier


@pytest.fixture
async def light(tmp_path: Path) -> AsyncIterator[_Light]:
    """An engine on SQLite with a FakeDriver and no browser or mailbox."""
    configs = StaticConfigProvider([asha_config()])
    notifier = RecordingNotifier()
    engine = build_engine(
        EngineSettings(data_dir=tmp_path / "data"),
        configs=configs,
        driver=FakeDriver(),
        notifier=notifier,
        sleeper=no_sleep,
    )
    await engine.prepare(migrate=True)
    try:
        yield _Light(engine, configs, notifier)
    finally:
        await engine.close()


async def _eligible(engine: Engine, title: str = "Backend Engineer") -> Opportunity:
    from testbed.catalog import job_posting

    posting = job_posting("backend-1", "http://acme-careers.localhost:8000").model_copy(
        update={"title": title}
    )
    created = await engine.store.upsert_posting(MEMBER, posting)
    decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    return await engine.store.record_screening(MEMBER, created.opportunity.id, decision)


_MODULES = {
    ModuleName.DISCOVERY: ScheduledModule.DISCOVERY,
    ModuleName.COLLECTOR: ScheduledModule.COLLECTOR,
    ModuleName.MONITOR: ScheduledModule.MAIL_MONITOR,
    ModuleName.INBOX: ScheduledModule.LINKEDIN_INBOX,
    ModuleName.OUTREACH: ScheduledModule.FOLLOW_UPS,
}


async def test_run_now_dispatches_every_module_through_the_ticker(light: _Light) -> None:
    recorder = _Recorder()
    runtime = EngineRuntime(
        light.engine,
        members=_members,
        runners={scheduled: recorder.runner(scheduled) for scheduled in _MODULES.values()},
    )
    controller = EngineRunController(light.engine, runtime)

    for module, scheduled in _MODULES.items():
        run_id = await controller.run_now(MEMBER, module)
        assert run_id.startswith("run-")
        assert await controller.drain() == []
        assert recorder.calls[-1] == (MEMBER, scheduled.value), module

    # "Run everything": discovery first, apply last (no eligible job: nothing to apply).
    recorder.calls.clear()
    await controller.run_now(MEMBER, None)
    assert await controller.drain() == []
    assert [m for _, m in recorder.calls] == [
        "discovery",
        "collector",
        "mail_monitor",
        "linkedin_inbox",
        "follow_ups",
    ]


async def test_run_now_refuses_what_cannot_run_now(light: _Light) -> None:
    recorder = _Recorder()
    runtime = EngineRuntime(
        light.engine,
        members=_members,
        runners={ScheduledModule.DISCOVERY: recorder.runner(ScheduledModule.DISCOVERY)},
    )
    controller = EngineRunController(light.engine, runtime)
    policy = light.engine.policy

    await policy.pause(MEMBER, ModuleName.DISCOVERY, PauseReason.MANUAL, "test")
    with pytest.raises(RunRefused, match="paused"):
        await controller.run_now(MEMBER, ModuleName.DISCOVERY)
    await policy.resume(MEMBER, ModuleName.DISCOVERY)

    # Outside the run window (H10): a one-hour window that opens in two hours.
    now = utc_now()
    window = RunWindow(
        start=(now + timedelta(hours=2)).time().replace(second=0, microsecond=0),
        end=(now + timedelta(hours=3)).time().replace(second=0, microsecond=0),
        timezone="UTC",
    )
    light.configs.set(asha_config(run_window=window))
    with pytest.raises(RunRefused, match="run window"):
        await controller.run_now(MEMBER, ModuleName.DISCOVERY)
    light.configs.set(asha_config())

    await policy.kill_switch.engage(member_id=MEMBER, reason="test", actor="member:asha")
    with pytest.raises(RunRefused, match="kill switch"):
        await controller.run_now(MEMBER, None)
    assert recorder.calls == []


async def test_a_failed_background_run_is_logged_audited_and_alerted(light: _Light) -> None:
    opp = await _eligible(light.engine)
    light.engine.workflow = _BrokenWorkflow(light.engine.services)
    controller = EngineRunController(light.engine, notifier=light.notifier)

    await controller.run_now(MEMBER, ModuleName.APPLY)
    failures = await controller.drain()

    assert [type(f) for f in failures] == [RuntimeError]
    assert await controller.drain() == []  # reported once
    events = await SqlAuditSink(light.engine.db).list_for_member(MEMBER)
    failed = [e for e in events if e.action == "console.run.failed"]
    assert [(e.outcome, e.reason) for e in failed] == [("failed", "RuntimeError")]
    [alert] = light.notifier.sent
    assert alert.kind is NotificationKind.OTHER
    assert "failed" in alert.title.lower()
    assert "could not be parsed" not in alert.body  # page text never reaches an alert
    stored = await light.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SCREENED_ELIGIBLE  # nothing half-done


async def test_a_durable_resume_is_queued_before_it_returns(light: _Light) -> None:
    opp = await _eligible(light.engine)
    runtime = EngineRuntime(light.engine, members=_members)
    runtime.running = True  # as while ``console serve`` runs the DBOS spine
    queued: list[OpportunityId] = []

    async def submit(member_id: MemberId, opportunity_id: OpportunityId) -> JobTicket:
        queued.append(opportunity_id)
        return JobTicket(
            workflow_id="wf-1", member_id=member_id, opportunity_id=opportunity_id, lane=Lane.PORTAL
        )

    async def broken(member_id: MemberId, opportunity_id: OpportunityId) -> JobTicket:
        del member_id, opportunity_id
        msg = "DBOS is not reachable"
        raise ConnectionError(msg)

    controller = EngineRunController(light.engine, runtime)
    runtime.submit = submit  # type: ignore[method-assign]
    await controller.resume_parked(MEMBER, opp.id, step="apply", inputs={})
    assert queued == [opp.id]  # handed over before returning

    runtime.submit = broken  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await controller.resume_parked(MEMBER, opp.id, step="apply", inputs={})
    runtime.running = False


async def test_a_needs_answer_resume_without_a_question_is_refused(light: _Light) -> None:
    opp = await _eligible(light.engine)
    controller = EngineRunController(light.engine)
    with pytest.raises(ValueError, match="which question"):
        await controller.resume_parked(
            MEMBER,
            opp.id,
            step="apply",
            inputs={"answer": "yes", "reason": "needs_answer", "detail": "  "},
        )
    assert len(light.engine.qa_banks.load(MEMBER)) == 0


# --------------------------------------------------------------------------- resume upload


async def test_resume_upload_becomes_a_fact_bank(light: _Light) -> None:
    importer = EngineResumeImporter(light.engine)
    summary = await importer.import_resume(
        MEMBER, "asha.md", _RESUME.read_bytes(), ImportFormat.MARKDOWN
    )
    assert summary.facts > 0
    assert summary.fact_bank_version == 1
    bank = await light.engine.fact_banks.latest(MEMBER)
    assert bank is not None
    assert len(bank.items) == summary.facts
    assert await importer.latest(MEMBER) == summary
    # The contact details seeded the profile (ON2).
    assert await light.engine.profiles.latest(MEMBER) is not None


async def test_an_unreadable_resume_is_refused_and_not_kept(light: _Light) -> None:
    importer = EngineResumeImporter(light.engine)
    with pytest.raises(ValueError, match=r"could not read broken\.pdf"):
        await importer.import_resume(
            MEMBER, "broken.pdf", b"%PDF-1.4 not really a pdf", ImportFormat.PDF
        )
    folder = member_dir(light.engine.settings.data_dir, MEMBER) / "imports"
    assert list(folder.iterdir()) == []
    assert await light.engine.fact_banks.latest(MEMBER) is None


async def test_run_now_writes_run_reports_on_the_real_engine(light: _Light) -> None:
    """H5/T4 on the wired engine: a module run and an apply run each write one report
    row; the apply row counts the job's outcome and usage."""
    recorder = _Recorder()
    runtime = EngineRuntime(
        light.engine,
        members=_members,
        runners={ScheduledModule.DISCOVERY: recorder.runner(ScheduledModule.DISCOVERY)},
    )
    controller = EngineRunController(light.engine, runtime)  # not started: jobs run inline
    await controller.run_now(MEMBER, ModuleName.DISCOVERY)
    assert await controller.drain() == []
    opp = await _eligible(light.engine)
    await controller.run_now(MEMBER, ModuleName.APPLY)
    assert await controller.drain() == []

    runs = await SqlRunLog(light.engine.db).recent_runs(MEMBER)
    by_module = {run["module"]: run for run in runs}
    assert set(by_module) == {"discovery", "apply"}
    assert by_module["discovery"]["status"] == "finished"
    apply = by_module["apply"]["summary"]
    assert apply["jobs_expected"] == 1
    assert apply["jobs_done"] == 1
    assert opp.id in apply["jobs"]
    assert "usage" in apply["jobs"][opp.id]
    assert by_module["apply"]["text"].startswith(by_module["apply"]["started_at"].strftime("%Y"))


async def test_run_now_discovery_is_the_full_search_and_applies_what_it_found(
    light: _Light,
) -> None:
    """ "Run discovery now" runs the full search, never the light fresh-jobs one (both
    belong to discovery); the jobs it found eligible are applied right after, on the
    apply run of that moment."""
    ran: list[str] = []

    class Found:
        eligible = 1

    async def full(member_id: MemberId, scheduled_at: datetime) -> Found:
        ran.append("discovery")
        await _eligible(light.engine)  # what the search found
        return Found()

    async def fresh(member_id: MemberId, scheduled_at: datetime) -> Found:
        ran.append("fresh_jobs")
        return Found()

    runtime = EngineRuntime(
        light.engine,
        members=_members,
        runners={ScheduledModule.DISCOVERY: full, ScheduledModule.FRESH_JOBS: fresh},
    )
    controller = EngineRunController(light.engine, runtime)  # not started: jobs run inline
    await controller.run_now(MEMBER, ModuleName.DISCOVERY)
    assert await controller.drain() == []

    assert ran == ["discovery"]
    runs = await SqlRunLog(light.engine.db).recent_runs(MEMBER)
    apply = next(run for run in runs if run["module"] == "apply")
    assert apply["summary"]["jobs_expected"] == 1
    assert apply["summary"]["jobs_done"] == 1
