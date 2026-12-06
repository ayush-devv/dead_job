"""H5/T4 run reports: every scheduled run writes one ``run_logs`` row with what it
applied to, skipped and parked by reason, its errors and its model usage, and the
member sees recent runs in ``policy status`` and the console run controls.
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.adapters import ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.driver import StepKind, StepResult, Usage
from snoozehire.contracts.jobs import JobPosting, ParkInfo, ParkReason, SourceKind, SourceRef
from snoozehire.contracts.resume import FactBank, JdExtraction, Profile
from snoozehire.spine.runtime import (
    JobTicket,
    ScheduledModule,
    Ticker,
    report_summary,
    run_error,
    run_id_for,
)
from snoozehire.spine.workflow import JobRunReport, JobRunStatus, JobWorkflow
from snoozehire.store.db import Database
from snoozehire.store.models import RunLogRow
from snoozehire.store.repositories import RunLogRepository, run_row_id
from snoozehire.store.runlog import STALE_RUN, SqlRunLog, describe_run
from tests.spine.harness import Harness, submitted
from tests.spine.resume_fakes import evaluation_result, resume_result
from tests.spine.test_run_budget_and_ticks import RecordingSubmit

AT = datetime(2026, 11, 30, 17, 30, tzinfo=UTC)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncGenerator[Database]:
    database = Database.for_sqlite_file(tmp_path / "runs.db")
    await database.create_all()
    yield database
    await database.dispose()


@pytest.fixture
def h(
    tmp_path: Path, asha_config: SnoozeHireConfig, asha_fact_bank: FactBank, asha_profile: Profile
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


def _second(posting: JobPosting) -> JobPosting:
    return posting.model_copy(
        update={
            "title": "Platform Engineer",
            "requisition_id": "TB-0009",
            "source_refs": [SourceRef(source=SourceKind.TESTBED, source_job_id="platform-9")],
        }
    )


def _jd(tokens: int) -> StepResult:
    jd = JdExtraction(title="Backend Engineer II", company="Acme Careers Testbed")
    return StepResult.ok(jd, usage=Usage(turns=1, input_tokens=tokens, cost_usd=0.01))


class InlineSubmit:
    """Runs each submitted job workflow at once, as the queue would later."""

    def __init__(self, workflow: JobWorkflow) -> None:
        self.workflow = workflow
        self.reports: list[JobRunReport] = []

    async def __call__(
        self, member_id: str, opportunity_id: str, *, run_id: str | None = None
    ) -> JobTicket:
        report = await self.workflow.run(member_id, opportunity_id, run_id=run_id)
        self.reports.append(report)
        return JobTicket(
            workflow_id=f"job:{member_id}:{opportunity_id}:t",
            member_id=member_id,
            opportunity_id=opportunity_id,
            lane="portal",  # type: ignore[arg-type]
        )


async def test_one_apply_tick_writes_one_row_with_outcomes_and_usage(
    h: Harness, db: Database, sample_posting: JobPosting
) -> None:
    log = SqlRunLog(db)
    services = dataclasses.replace(h.services(), run_log=log)
    await h.eligible(sample_posting)
    newer = await h.eligible(_second(sample_posting))
    # Newest first: the newer job is tailored and submitted; then the older one is
    # tailored and the portal shows a CAPTCHA.
    for tokens in (1200, 800):
        h.driver.queue(_jd(tokens), kind=StepKind.JD_EXTRACT)
        h.driver.queue(resume_result(), kind=StepKind.TAILOR)
        h.driver.queue(evaluation_result(92.0), kind=StepKind.EVALUATE)
        h.scorer.queue(h.scorer.report(92.0))
    captcha = ParkInfo(reason=ParkReason.CAPTCHA, detail="captcha on the form")
    h.executor.queue(
        submitted(),
        ApplyOutcome(status=ApplyStatus.PARKED, reason="captcha", park=captcha),
    )
    submit = InlineSubmit(JobWorkflow(services))

    tick = await Ticker(services, submit).tick("asha", ScheduledModule.APPLY, AT)

    assert tick.status == "ran"
    assert [r.status for r in submit.reports] == [JobRunStatus.SUBMITTED, JobRunStatus.PARKED]
    runs = await log.recent_runs("asha")
    assert len(runs) == 1  # one tick, one row
    run = runs[0]
    assert run["id"] == run_id_for("asha", ScheduledModule.APPLY, AT)
    assert run["module"] == "apply"
    assert run["status"] == "finished"
    summary = run["summary"]
    assert summary["jobs_expected"] == 2
    assert summary["jobs_done"] == 2
    assert summary["applied"] == 1
    assert summary["parked"] == {"captcha": 1}
    assert summary["errors"] == 0
    assert summary["jobs"][newer.id]["status"] == "submitted"
    usage = run["usage"]
    assert usage["input_tokens"] == 2000  # the two JD steps
    assert usage["output_tokens"] == sum(r.usage.output_tokens for r in submit.reports) > 0
    assert usage["turns"] == sum(r.usage.turns for r in submit.reports)
    assert usage["cost_usd"] == pytest.approx(0.02)
    assert "1 applied" in run["text"]
    assert "parked 1 (captcha 1)" in run["text"]
    assert "tokens 2k in" in run["text"]


async def test_the_next_run_carries_a_token_estimate(db: Database) -> None:
    """T4: estimated tokens per run, from the member's recent tokens per job."""
    repo = RunLogRepository(db, "asha")
    await repo.open("r1", "apply", jobs=2)
    usage = {"input_tokens": 3000, "output_tokens": 100, "cost_usd": 0.5}
    await repo.add_job("r1", "o-1", {"status": "submitted"}, usage)
    await repo.add_job("r1", "o-2", {"status": "skipped"}, usage)
    summary = await repo.open("r2", "apply", jobs=4)
    assert summary["estimate"] == {
        "input_tokens": 12000,
        "output_tokens": 400,
        "cost_usd": 2.0,
        "basis_jobs": 2,
    }
    text = describe_run((await repo.recent(limit=1))[0])
    assert "estimated 12k in" in text


async def test_replayed_job_reports_count_once_and_long_ids_fit(db: Database) -> None:
    """A DBOS step may replay: the same job reported twice is one entry. A long member
    ID makes a run ID longer than the column; it is hashed to fit."""
    member = "a" * 120
    run_id = run_id_for(member, ScheduledModule.APPLY, AT)
    assert len(run_id) > 128
    repo = RunLogRepository(db, member)
    await repo.open(run_id, "apply", jobs=2)
    await repo.open(run_id, "apply", jobs=2)  # a replayed tick step: still one row
    entry = {"status": "failed", "detail": "network"}
    await repo.add_job(run_id, "o-1", entry, {"input_tokens": 10})
    await repo.add_job(run_id, "o-1", entry, {"input_tokens": 10})
    runs = await repo.recent()
    assert len(runs) == 1
    assert runs[0]["id"] == run_row_id(run_id)
    assert len(runs[0]["id"]) <= 128
    assert runs[0]["summary"]["jobs_done"] == 1
    assert runs[0]["summary"]["errors"] == 1
    assert runs[0]["usage"] == {"input_tokens": 10}
    assert runs[0]["status"] == "running"  # one of two jobs reported


class _DiscoveryLike(BaseModel):
    member_id: str
    found: int = 0
    new: int = 0
    skip_reasons: dict[str, int] = Field(default_factory=dict[str, int])
    notes: list[str] = Field(default_factory=list[str])
    stopped: str | None = None


async def test_a_module_tick_writes_its_report_counts(h: Harness, db: Database) -> None:
    log = SqlRunLog(db)
    services = dataclasses.replace(h.services(), run_log=log)

    async def discovery(member_id: str, scheduled_at: datetime) -> _DiscoveryLike:
        return _DiscoveryLike(
            member_id=member_id,
            found=12,
            new=3,
            skip_reasons={"location": 2, "blocklist": 1},
            notes=["page text that is never stored", "another"],
        )

    ticker = Ticker(services, RecordingSubmit(), {ScheduledModule.DISCOVERY: discovery})
    assert (await ticker.tick("asha", ScheduledModule.DISCOVERY, AT)).status == "ran"
    [run] = await log.recent_runs("asha")
    assert run["module"] == "discovery"
    assert run["status"] == "finished"
    assert run["summary"]["found"] == 12
    assert run["summary"]["skip_reasons"] == {"location": 2, "blocklist": 1}
    assert run["summary"]["notes"] == 2  # counted, not stored
    assert "never stored" not in str(run["summary"])
    assert "skip reasons: location 2, blocklist 1" in run["text"]


async def test_a_failed_module_tick_is_reported_with_its_error_and_first_line(
    h: Harness, db: Database
) -> None:
    # Seen live: every Playwright failure was logged as just "Error". The first line of
    # the message says what failed; the call log and page text after it stay out.
    log = SqlRunLog(db)
    services = dataclasses.replace(h.services(), run_log=log)

    async def broken(member_id: str, scheduled_at: datetime) -> None:
        msg = "Target page, context or browser has been closed\nCall log:\n  secret page text"
        raise RuntimeError(msg)

    ticker = Ticker(services, RecordingSubmit(), {ScheduledModule.COLLECTOR: broken})
    with pytest.raises(RuntimeError):
        await ticker.tick("asha", ScheduledModule.COLLECTOR, AT)
    [run] = await log.recent_runs("asha")
    assert run["status"] == "failed"
    error = "RuntimeError: Target page, context or browser has been closed"
    assert run["summary"]["error"] == error
    assert "secret page text" not in str(run)
    assert run["text"].endswith(f"error: {error}")


def test_a_run_error_is_cut_short() -> None:
    assert run_error(ValueError("x" * 1000)) == ("ValueError: " + "x" * 1000)[:300]
    assert run_error(TimeoutError()) == "TimeoutError"
    assert run_error(OSError("  \n")) == "OSError"


async def test_a_run_log_failure_never_stops_the_run(h: Harness) -> None:
    class BrokenLog:
        async def open_run(self, *args: object, **kwargs: object) -> None:
            raise OSError("disk full")

        async def close_run(self, *args: object, **kwargs: object) -> None:
            raise OSError("disk full")

        async def add_job(self, *args: object, **kwargs: object) -> None:
            raise OSError("disk full")

    services = dataclasses.replace(h.services(), run_log=BrokenLog())  # type: ignore[arg-type]
    ran: list[str] = []

    async def monitor(member_id: str, scheduled_at: datetime) -> dict[str, int]:
        ran.append(member_id)
        return {"events": 0}

    ticker = Ticker(services, RecordingSubmit(), {ScheduledModule.MAIL_MONITOR: monitor})
    assert (await ticker.tick("asha", ScheduledModule.MAIL_MONITOR, AT)).status == "ran"
    assert ran == ["asha"]


def test_report_summary_keeps_counts_only() -> None:
    class Plain:
        __slots__ = ("events", "nested", "replies")

        def __init__(self) -> None:
            self.replies = 2
            self.events = ["x", "y", "z"]
            self.nested = _DiscoveryLike(member_id="asha", found=1)

    summary = report_summary(Plain())
    assert summary["replies"] == 2
    assert summary["events"] == 3
    assert summary["nested"] == {
        "member_id": "asha",
        "found": 1,
        "new": 0,
        "skip_reasons": {},
        "notes": 0,
    }
    assert report_summary(None) == {}


def test_report_summary_takes_any_report_shape() -> None:
    assert report_summary({"sent": 2, "skipped": ["a"]}) == {"sent": 2, "skipped": 1}
    assert report_summary(3) == {"result": 3}
    assert report_summary(["x", "y"]) == {"result": 2}


async def test_recent_runs_keep_the_apply_run_visible_among_frequent_mail_checks(
    db: Database,
) -> None:
    log = SqlRunLog(db)
    repo = RunLogRepository(db, "asha")
    await repo.open("asha:apply:20261129T230000", "apply", jobs=0)
    await repo.open("asha:apply:20261130T230000", "apply", jobs=0)
    for minute in range(12):
        run_id = f"asha:mail_monitor:20261201T{minute:02d}0000"
        await repo.open(run_id, "mail_monitor")
        await repo.close(run_id, status="finished", summary={"replies": 0})
    runs = await log.recent_runs("asha", limit=3)
    assert [r["module"] for r in runs] == ["mail_monitor", "apply", "apply"]
    assert runs[1]["summary"]["run_id"] == "asha:apply:20261130T230000"


async def test_a_new_run_closes_its_modules_runs_left_running(db: Database) -> None:
    """Seen live: an apply run whose jobs were already queued under an earlier run never
    got their reports and stayed ``running``. The module's next run closes it once it is
    :data:`STALE_RUN` old; younger runs and other modules are left alone."""
    log = SqlRunLog(db)
    repo = RunLogRepository(db, "asha")
    await repo.open("old-apply", "apply", jobs=3)
    await repo.open("old-mail", "mail_monitor")
    await repo.open("recent-apply", "apply", jobs=1)
    async with db.transaction() as session:
        for run_id in ("old-apply", "old-mail"):
            row = await session.get(RunLogRow, run_id)
            assert row is not None
            row.started_at = utc_now() - STALE_RUN - timedelta(minutes=1)

    await log.open_run("asha", "new-apply", "apply", jobs=2)

    runs = {r["id"]: r for r in await repo.recent()}
    assert runs["old-apply"]["status"] == "interrupted"
    assert runs["old-apply"]["summary"]["error"] == "still running 12 hours later"
    assert runs["old-mail"]["status"] == "running"  # another module
    assert runs["recent-apply"]["status"] == "running"  # may still be working
    assert runs["new-apply"]["status"] == "running"
    assert "apply interrupted" in describe_run(runs["old-apply"])
