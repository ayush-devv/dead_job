"""The DBOS runtime (ADR-0003 option B): durable job workflows, one LinkedIn job per
member, a server-wide limit, schedules per member, kill switch, crash recovery
(H1, H3, H7, H9, S1, TM7). Real DBOS on a temporary SQLite file; no network."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dbos import DBOS, SetWorkflowID
from typer.testing import CliRunner

from snoozehire.contracts.config import ScheduleConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Opportunity,
    ParkReason,
    PortalKind,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.resume import (
    FabricationCheck,
    FactBank,
    IterationRecord,
    LoopStopReason,
    OutputFormat,
    Profile,
    Provenance,
    ResumeArtifact,
    ScoreReport,
    TailoredResume,
)
from snoozehire.contracts.tools import ToolName
from snoozehire.mcp import JobTokenService
from snoozehire.spine.apply import parked_outcome
from snoozehire.spine.ats_loop import jd_sha256
from snoozehire.spine.dbos_runtime import (
    SPINE_WORKFLOW_VERSION,
    DbosSpine,
    check_sqlite,
    module_tick_workflow,
    schedule_name,
)
from snoozehire.spine.history import purge_member_workflows
from snoozehire.spine.lanes import Lane, QueueLimits
from snoozehire.spine.runtime import ScheduledModule, SpineRuntime, run_id_for
from snoozehire.spine.workflow import JobRunStatus
from snoozehire.store.cli import app as store_app
from snoozehire.store.db import Database
from snoozehire.store.runlog import SqlRunLog
from tests.spine.harness import Harness, ScriptedExecutor

ENGINE_DIR = Path(__file__).parents[2]


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile, executor=ScriptedExecutor())


@pytest.fixture
async def spine(h: Harness, tmp_path: Path) -> AsyncIterator[DbosSpine]:
    runtime = DbosSpine(
        h.services(),
        database_url=f"sqlite:///{(tmp_path / 'dbos.sqlite').as_posix()}",
        limits=QueueLimits(server_concurrency=3, per_member_linkedin=1),
        tokens=JobTokenService(),
        polling_interval_s=0.05,
        extra_config={"scheduler_polling_interval_sec": 0.2},
    )
    await runtime.start()
    yield runtime
    await runtime.stop()


def _route(lane: Lane, n: int) -> ApplyRoute:
    if lane is Lane.LINKEDIN:
        return ApplyRoute(
            kind=ApplyRouteKind.LINKEDIN_EASY_APPLY,
            url=f"https://www.linkedin.com/jobs/view/{1000 + n}",
            portal=PortalKind.LINKEDIN,
        )
    return ApplyRoute(
        kind=ApplyRouteKind.EXTERNAL_PORTAL,
        url=f"http://127.0.0.1:8000/jobs/backend-{n}",
        portal=PortalKind.TESTBED,
    )


async def _prepared(
    h: Harness, posting: JobPosting, member: str, lane: Lane, n: int
) -> Opportunity:
    """An opportunity already tailored (state prepared, provenance saved)."""
    variant = posting.model_copy(
        update={
            "title": f"Backend Engineer {n}",
            "requisition_id": f"TB-{member}-{n}",
            "source_refs": [SourceRef(source=SourceKind.TESTBED, source_job_id=f"{member}-{n}")],
            "apply_route": _route(lane, n),
        }
    )
    created = await h.store.upsert_posting(member, variant)
    opp = created.opportunity
    decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    await h.store.record_screening(member, opp.id, decision)
    artifact = ResumeArtifact(
        path=f"/data/{member}/resumes/{opp.id}/resume.pdf",
        sha256="c" * 64,
        format=OutputFormat.PDF,
        page_count=1,
    )
    record = IterationRecord(
        iteration=1,
        resume=TailoredResume(member_id=member, fact_bank_version=1, iteration=1),
        ats=ScoreReport(total=91.0),
        fabrication=FabricationCheck(passed=True),
        combined_score=91.0,
        artifact=artifact,
    )
    provenance = Provenance(
        member_id=member,
        opportunity_id=opp.id,
        fact_bank_version=1,
        jd_sha256=jd_sha256(variant.description),
        iterations=[record],
        chosen_iteration=1,
        stop_reason=LoopStopReason.TARGET_REACHED,
        artifact=artifact,
    )
    await h.provenance.save(provenance, variant.description)
    await h.store.transition(member, opp.id, LifecycleState.PREPARED, reason="test", actor="test")
    return opp


def _add_member(h: Harness, member: str, timezone: str = "Asia/Kolkata") -> None:
    h.configs[member] = h.config.model_copy(update={"member_id": member, "timezone": timezone})


async def _wait_until(predicate: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(10):
        while not await predicate():  # noqa: ASYNC110 - polls state DBOS changes on its own
            await asyncio.sleep(0.05)


def _jobs_at_least(h: Harness, n: int) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        return len(h.executor.jobs) >= n

    return check


def _in_state(
    h: Harness, opportunity_id: str, state: LifecycleState
) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        return (await h.state(opportunity_id)).state is state

    return check


# --------------------------------------------------------------------------- jobs


async def test_runtime_satisfies_the_interface(spine: DbosSpine) -> None:
    assert isinstance(spine, SpineRuntime)


async def test_job_workflow_runs_end_to_end(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()

    ticket = await spine.submit_job("asha", opp.id)
    report = await spine.wait(ticket)

    assert ticket.lane is Lane.PORTAL
    assert ticket.workflow_id.startswith(f"job:asha:{opp.id}:")
    assert report.status is JobRunStatus.SUBMITTED, report.detail
    assert (await h.state(opp.id)).state is LifecycleState.SUBMITTED
    steps = await DBOS.list_workflow_steps_async(ticket.workflow_id)
    names = [s["function_name"] for s in steps]
    assert names[:3] == ["plan", "load_inputs", "jd_extract"]
    assert "ats_round_1" in names
    assert names[-2:] == ["apply", "record"]
    # A pinned application version, so an engine update does not strand jobs.
    (row,) = await DBOS.list_workflows_async(workflow_ids=[ticket.workflow_id])
    assert row.app_version == SPINE_WORKFLOW_VERSION


async def test_one_linkedin_job_per_member_and_three_per_server(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    h.executor.delay_s = 0.4
    members = ["asha", "ravi", "meera", "dev"]
    for member in members[1:]:
        _add_member(h, member)
    opps = [
        (member, await _prepared(h, sample_posting, member, Lane.LINKEDIN, n))
        for member in members
        for n in range(2)
    ]

    tickets = [await spine.submit_job(member, opp.id) for member, opp in opps]
    reports = await asyncio.gather(*(spine.wait(t) for t in tickets))

    assert all(r.status is JobRunStatus.SUBMITTED for r in reports)
    assert all(t.lane is Lane.LINKEDIN for t in tickets)
    assert max(h.executor.max_running.values()) == 1  # one LinkedIn job per member (S1)
    assert h.executor.max_total <= 3  # server-wide limit (TM7)
    assert h.executor.max_total >= 2  # members ran in parallel


async def test_portal_jobs_of_one_member_share_only_the_server_limit(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    h.executor.delay_s = 0.4
    opps = [await _prepared(h, sample_posting, "asha", Lane.PORTAL, n) for n in range(5)]
    tickets = [await spine.submit_job("asha", opp.id) for opp in opps]
    await asyncio.gather(*(spine.wait(t) for t in tickets))
    assert h.executor.max_total <= 3
    assert h.executor.max_running["asha"] >= 2


async def test_submitting_twice_returns_the_active_workflow(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    h.executor.delay_s = 0.3
    opp = await _prepared(h, sample_posting, "asha", Lane.PORTAL, 1)
    first = await spine.submit_job("asha", opp.id)
    second = await spine.submit_job("asha", opp.id)
    assert first.workflow_id == second.workflow_id
    await spine.wait(first)
    assert len(h.executor.jobs) == 1


async def test_resolved_park_starts_a_new_workflow_that_skips_tailoring(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(parked_outcome(ParkReason.NEEDS_ANSWER, "notice period?"))
    first = await spine.wait(await spine.submit_job("asha", opp.id))
    assert first.status is JobRunStatus.PARKED
    calls = len(h.driver.calls)

    await h.store.unpark("asha", opp.id, resolution="answered")
    ticket = await spine.submit_job("asha", opp.id)
    second = await spine.wait(ticket)

    assert second.status is JobRunStatus.SUBMITTED
    assert len(h.driver.calls) == calls  # H9: finished steps are not redone
    names = [s["function_name"] for s in await DBOS.list_workflow_steps_async(ticket.workflow_id)]
    assert names == ["plan", "apply", "record"]


async def test_unknown_opportunity_is_refused(spine: DbosSpine) -> None:
    with pytest.raises(Exception, match="no opportunity"):
        await spine.submit_job("asha", "opp-404")


# --------------------------------------------------------------------------- kill switch


async def test_halt_revokes_tokens_and_cancels_queued_jobs(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    h.executor.delay_s = 1.0
    opps = [await _prepared(h, sample_posting, "asha", Lane.LINKEDIN, n) for n in range(3)]
    tickets = [await spine.submit_job("asha", o.id) for o in opps]
    tokens = spine.tokens
    assert tokens is not None
    live = tokens.issue("asha", opps[0].id, [ToolName.OBSERVE]).token.get_secret_value()
    await _wait_until(_jobs_at_least(h, 1))

    await h.policy.kill_switch.engage(member_id="asha", reason="stop", actor="member:asha")
    cancelled = await spine.halt("asha", "kill switch")

    assert cancelled >= 2  # the running one and the queued ones
    with pytest.raises(Exception, match="revoked"):
        tokens.verify(live)
    rows = await DBOS.list_workflows_async(workflow_ids=[t.workflow_id for t in tickets[1:]])
    assert {r.status for r in rows} == {"CANCELLED"}
    await asyncio.sleep(1.2)
    assert len(h.executor.jobs) == 1  # nothing else was applied


# --------------------------------------------------------------------------- schedules


async def test_schedules_per_member_in_their_time_zone(spine: DbosSpine, h: Harness) -> None:
    _add_member(h, "ravi", timezone="Europe/London")
    ravi = h.configs["ravi"].model_copy(update={"schedules": ScheduleConfig(apply="15 1 * * *")})
    await spine.apply_schedules([h.config, ravi])

    schedules = {s["schedule_name"]: s for s in await DBOS.list_schedules_async()}
    assert len(schedules) == 2 * len(ScheduledModule)
    asha_apply = schedules[schedule_name("asha", ScheduledModule.APPLY)]
    assert asha_apply["schedule"] == "0 23 * * *"
    assert asha_apply["cron_timezone"] == "Asia/Kolkata"
    assert asha_apply["context"] == {"member_id": "asha", "module": "apply"}
    ravi_apply = schedules[schedule_name("ravi", ScheduledModule.APPLY)]
    assert ravi_apply["schedule"] == "15 1 * * *"
    assert ravi_apply["cron_timezone"] == "Europe/London"

    await spine.remove_schedules("ravi")
    names = {s["schedule_name"] for s in await DBOS.list_schedules_async()}
    assert not any(n.startswith("ravi:") for n in names)


async def test_apply_tick_enqueues_due_jobs(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    opps = [await _prepared(h, sample_posting, "asha", Lane.PORTAL, n) for n in range(2)]
    handle = await DBOS.start_workflow_async(
        module_tick_workflow, datetime.now(UTC), {"member_id": "asha", "module": "apply"}
    )
    await handle.get_result()
    await _wait_until(_jobs_at_least(h, 2))
    for opp in opps:
        await _wait_until(_in_state(h, opp.id, LifecycleState.SUBMITTED))
    assert len(h.executor.jobs) == 2


async def test_tick_respects_kill_switch_and_pause(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    await _prepared(h, sample_posting, "asha", Lane.PORTAL, 1)
    await h.policy.kill_switch.engage(member_id=None, reason="stop", actor="admin:a1")
    handle = await DBOS.start_workflow_async(
        module_tick_workflow, datetime.now(UTC), {"member_id": "asha", "module": "apply"}
    )
    await handle.get_result()
    await asyncio.sleep(0.5)
    assert h.executor.jobs == []


async def test_other_module_ticks_run_their_runner(spine: DbosSpine, h: Harness) -> None:
    ran: list[tuple[str, datetime]] = []

    async def discovery(member_id: str, scheduled_at: datetime) -> None:
        ran.append((member_id, scheduled_at))

    spine.ticker.register(ScheduledModule.DISCOVERY, discovery)
    with pytest.raises(ValueError, match="already registered"):
        spine.ticker.register(ScheduledModule.DISCOVERY, discovery)
    with pytest.raises(ValueError, match="belongs to the spine"):
        spine.ticker.register(ScheduledModule.APPLY, discovery)
    at = datetime(2026, 11, 30, 17, 0, tzinfo=UTC)
    handle = await DBOS.start_workflow_async(
        module_tick_workflow, at, {"member_id": "asha", "module": "discovery"}
    )
    await handle.get_result()
    assert ran == [("asha", at)]
    report = await spine.ticker.tick("asha", ScheduledModule.COLLECTOR, at)
    assert report.status == "skipped"


async def test_one_spine_per_process(spine: DbosSpine, h: Harness, tmp_path: Path) -> None:
    other = DbosSpine(h.services(), database_url=f"sqlite:///{(tmp_path / 'x.sqlite').as_posix()}")
    with pytest.raises(RuntimeError, match="already running"):
        await other.start()


# --------------------------------------------------------------------------- recovery (H3)


def _phase(db: Path, work: Path, phase: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ENGINE_DIR), str(ENGINE_DIR / "src")])}
    return subprocess.run(  # noqa: S603 - fixed argv, our own interpreter and module
        [sys.executable, "-m", "tests.spine.dbos_crash_app", db.as_posix(), str(work), phase],
        cwd=ENGINE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


def test_kill_9_mid_workflow_resumes_without_redoing_finished_steps(tmp_path: Path) -> None:
    db = tmp_path / "crash.sqlite"
    first = _phase(db, tmp_path, "start")
    assert first.returncode == 9, first.stderr
    assert (tmp_path / "steps.log").read_text(encoding="utf-8").split() == ["one"]

    second = _phase(db, tmp_path, "recover")
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout.strip().splitlines()[-1]) == {"one": 1, "two": 2}
    # Step one ran exactly once; the recovered run replayed its checkpoint (H3).
    assert (tmp_path / "steps.log").read_text(encoding="utf-8").split() == ["one", "two"]


# --------------------------------------------------------------------------- run reports (H5)


async def test_overnight_apply_tick_writes_one_finished_run_report(
    h: Harness, tmp_path: Path, sample_posting: JobPosting
) -> None:
    """H5/T4 on the durable path: the scheduled apply tick (a DBOS workflow) opens one
    report row and each queued job adds its outcome in its last step; the row finishes
    when every job reported."""
    db = Database.for_sqlite_file(tmp_path / "app.db")
    await db.create_all()
    log = SqlRunLog(db)
    runtime = DbosSpine(
        dataclasses.replace(h.services(), run_log=log),
        database_url=f"sqlite:///{(tmp_path / 'dbos.sqlite').as_posix()}",
        limits=QueueLimits(server_concurrency=3, per_member_linkedin=1),
        tokens=JobTokenService(),
        polling_interval_s=0.05,
    )
    await runtime.start()
    try:
        for n in range(2):
            await _prepared(h, sample_posting, "asha", Lane.PORTAL, n)
        at = datetime(2026, 11, 30, 23, 0, tzinfo=UTC)
        handle = await DBOS.start_workflow_async(
            module_tick_workflow, at, {"member_id": "asha", "module": "apply"}
        )
        await handle.get_result()

        async def finished() -> bool:
            runs = await log.recent_runs("asha")
            return bool(runs) and runs[0]["status"] == "finished"

        await _wait_until(finished)
        [run] = await log.recent_runs("asha")
        assert run["id"] == run_id_for("asha", ScheduledModule.APPLY, at)
        assert run["summary"]["jobs_expected"] == 2
        assert run["summary"]["jobs_done"] == 2
        assert run["summary"]["applied"] == 2
        for row in await DBOS.list_workflows_async(workflow_id_prefix="job:asha:"):
            steps = await DBOS.list_workflow_steps_async(row.workflow_id)
            assert steps[-1]["function_name"] == "run_log"  # replay-safe: a recorded step
    finally:
        await runtime.stop()
        await db.dispose()


# --------------------------------------------------------------------------- erasure (PV4)


def _member_history(path: Path, member: str) -> list[str]:
    """Every value in the DBOS tables that is one of ``member``'s workflow IDs or
    schedule names (read straight from SQLite, whatever the schema)."""
    names = {schedule_name(member, module) for module in ScheduledModule}
    found: list[str] = []
    with sqlite3.connect(path) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            for row in conn.execute(f'SELECT * FROM "{table}"'):  # noqa: S608 - our own tables
                for value in row:
                    if isinstance(value, str) and (
                        value.startswith((f"job:{member}:", f"sched-{member}:")) or value in names
                    ):
                        found.append(f"{table}:{value}")
    return found


async def test_store_delete_erases_the_members_workflow_history(
    h: Harness, tmp_path: Path, sample_posting: JobPosting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DBOS keeps each step's output (config, fact bank, tailored text) so a run can
    resume; ``store delete`` removes the member's workflows and schedules from it and
    leaves another member's history alone."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database = data_dir / "snoozehire.db"  # the engine's default: DBOS in the same file
    _add_member(h, "ravi")
    runtime = DbosSpine(
        h.services(),
        database_url=f"sqlite:///{database.as_posix()}",
        limits=QueueLimits(server_concurrency=3, per_member_linkedin=1),
        tokens=JobTokenService(),
        polling_interval_s=0.05,
    )
    await runtime.start()
    try:
        await runtime.apply_schedules([h.configs["asha"], h.configs["ravi"]])
        for n, member in enumerate(("asha", "ravi")):
            opp = await _prepared(h, sample_posting, member, Lane.PORTAL, n)
            await runtime.wait(await runtime.submit_job(member, opp.id))
        at = datetime(2026, 11, 30, 22, 30, tzinfo=UTC)
        with SetWorkflowID(f"sched-{schedule_name('asha', ScheduledModule.DISCOVERY)}-{at}"):
            tick = await DBOS.start_workflow_async(
                module_tick_workflow, at, {"member_id": "asha", "module": "discovery"}
            )
        await tick.get_result()
    finally:
        await runtime.stop()
    assert _member_history(database, "asha")  # job, tick and schedules are there
    ravi_before = _member_history(database, "ravi")
    assert ravi_before

    monkeypatch.setenv("SNOOZEHIRE_DATA_DIR", str(data_dir))
    monkeypatch.delenv("SNOOZEHIRE_DATABASE_URL", raising=False)
    args = ["delete", "--member", "asha", "--yes", "--no-keyring"]
    with ThreadPoolExecutor(max_workers=1) as pool:  # the CLI runs its own event loop
        result = await asyncio.get_running_loop().run_in_executor(
            pool, CliRunner().invoke, store_app, args
        )
    assert result.exit_code == 0, result.output
    assert "2 workflow run(s)" in result.output

    assert _member_history(database, "asha") == []
    assert _member_history(database, "ravi") == ravi_before
    assert purge_member_workflows(f"sqlite:///{database.as_posix()}", "asha") == 0


@pytest.mark.skipif(sys.version_info < (3, 12), reason="DBOS needs subsec only on 3.12+")
def test_a_sqlite_too_old_for_dbos_is_refused_with_a_clear_message() -> None:
    """Found live: on SQLite 3.40 (Debian 12) DBOS's unixepoch('subsec') is NULL and
    the engine crash-looped on a NOT NULL constraint. It now says what is wrong."""
    with pytest.raises(RuntimeError, match=r"SQLite is 3\.40\.1; SnoozeHire needs 3\.42"):
        check_sqlite("sqlite:///data/dbos.sqlite", (3, 40, 1))
    check_sqlite("sqlite:///data/dbos.sqlite", (3, 42, 0))
    check_sqlite("postgresql://db/snoozehire", (3, 40, 1))  # not SQLite: not checked
    check_sqlite("sqlite:///data/dbos.sqlite")  # this Python's own SQLite is new enough


# --------------------------------------------------------------------------- fresh jobs


async def test_the_newest_posting_runs_first_in_the_linkedin_lane(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    """Early applicants are read first: while the member's LinkedIn lane is busy, DBOS
    takes the job posted most recently next, even when an older one was queued first."""
    h.executor.delay_s = 0.3
    now = h.clock()

    def posted(minutes: int) -> JobPosting:
        return sample_posting.model_copy(update={"posted_at": now - timedelta(minutes=minutes)})

    busy = await _prepared(h, posted(5), "asha", Lane.LINKEDIN, 0)
    old = await _prepared(h, posted(3 * 24 * 60), "asha", Lane.LINKEDIN, 1)
    new = await _prepared(h, posted(20), "asha", Lane.LINKEDIN, 2)
    first = await spine.submit_job("asha", busy.id)
    await _wait_until(_jobs_at_least(h, 1))  # the lane is busy
    later = [await spine.submit_job("asha", old.id), await spine.submit_job("asha", new.id)]
    await asyncio.gather(spine.wait(first), *(spine.wait(t) for t in later))
    order = [job.opportunity_id for job in h.executor.jobs]
    assert order == [busy.id, new.id, old.id]


async def test_a_fresh_jobs_tick_that_finds_jobs_applies_right_away(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting
) -> None:
    """The search runs as a DBOS step (no enqueueing inside it): the workflow enqueues
    the jobs the search selected, as the apply run of that moment."""
    opp = await _prepared(h, sample_posting, "asha", Lane.PORTAL, 1)

    class Found:
        eligible = 1

    async def fresh(member_id: str, scheduled_at: datetime) -> Found:
        return Found()

    spine.ticker.register(ScheduledModule.FRESH_JOBS, fresh)
    handle = await DBOS.start_workflow_async(
        module_tick_workflow, datetime.now(UTC), {"member_id": "asha", "module": "fresh_jobs"}
    )
    await handle.get_result()
    await _wait_until(_in_state(h, opp.id, LifecycleState.SUBMITTED))


async def test_the_scheduled_apply_run_selects_jobs_like_every_other_runtime(
    spine: DbosSpine, h: Harness, sample_posting: JobPosting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Found live: the DBOS apply run picked due jobs itself and skipped the revive and
    CAPTCHA-pacing steps, so a site that showed a check was never slowed down."""
    await _prepared(h, sample_posting, "asha", Lane.PORTAL, 1)
    calls: list[str] = []

    async def select_due(member_id: str, config: SnoozeHireConfig) -> list[Opportunity]:
        calls.append(member_id)
        return []  # e.g. every due job is on a resting site

    monkeypatch.setattr(spine.ticker, "select_due", select_due)
    handle = await DBOS.start_workflow_async(
        module_tick_workflow, datetime.now(UTC), {"member_id": "asha", "module": "apply"}
    )
    await handle.get_result()
    await asyncio.sleep(0.3)
    assert calls == ["asha"]
    assert h.executor.jobs == []
