"""The console's live view of the engine (in-memory board, step runner wrapper): the
workflow's steps keep their names and order, results and errors pass through, and only
names, outcomes, hosts and ATS scores are published."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import Parked
from snoozehire.contracts.jobs import JobPosting, ParkReason
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.live import LiveBoard
from snoozehire.spine.steps import JsonDict, LiveStepRunner, MemoryStepRunner, run_guarded
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow
from tests.spine.harness import Harness


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def test_the_board_keeps_the_newest_events_per_member() -> None:
    clock = Clock()
    board = LiveBoard(clock=clock, size=3)
    for i in range(5):
        board.publish("asha", "opp-1", "stage", f"step_{i}", "ok")
    board.publish("bo", "opp-9", "stage", "plan", "started")
    events = board.events("asha")
    assert [e.name for e in events] == ["step_2", "step_3", "step_4"]
    assert [e.name for e in board.events("asha", after=events[1].seq)] == ["step_4"]
    assert [e.opportunity_id for e in board.events("bo")] == ["opp-9"]
    assert board.events("nobody") == []


def test_the_active_job_ends_with_its_run_or_when_it_goes_quiet() -> None:
    clock = Clock()
    board = LiveBoard(clock=clock)
    assert board.active("asha") is None
    board.publish("asha", "opp-1", "stage", "apply", "started")
    assert board.active("asha") == "opp-1"
    clock.now += timedelta(minutes=20)
    assert board.active("asha") is None
    board.publish("asha", "opp-2", "stage", "plan", "started")
    board.publish("asha", "opp-2", "done", "job", "submitted")
    assert board.active("asha") is None


def test_a_session_publisher_records_the_action_and_host_only() -> None:
    board = LiveBoard()
    board.for_job("asha", "opp-1")("goto", "ok", "Careers.Initech.example")
    (event,) = board.events("asha")
    assert (event.kind, event.name, event.status, event.host) == (
        "action",
        "goto",
        "ok",
        "careers.initech.example",
    )


def test_publishing_never_raises() -> None:
    board = LiveBoard()
    board.publish("asha", "opp-1", "stage", "x" * 5000, "ok", score="not a number")  # type: ignore[arg-type]
    (event,) = board.events("asha")
    assert len(event.name) <= 60
    assert event.score is None


async def test_the_wrapper_passes_results_and_errors_through() -> None:
    board = LiveBoard()
    inner = MemoryStepRunner()
    runner = LiveStepRunner(inner, board, "asha", "opp-1")

    async def round_two() -> JsonDict:
        return {"combined_score": 91.5, "resume_text": "Asha Test, Python, ..."}

    async def parks() -> JsonDict:
        raise Parked(ParkReason.NEEDS_ANSWER, "no saved answer for: Prefix")

    assert (await runner.run("ats_round_2", round_two))["combined_score"] == 91.5
    with pytest.raises(Parked):
        await run_guarded(runner, "apply", parks)
    assert inner.executed == ["ats_round_2", "apply"]  # same names, same order
    events = [(e.name, e.status, e.score) for e in board.events("asha")]
    assert events == [
        ("ats_round_2", "started", None),
        ("ats_round_2", "ok", 91.5),
        ("apply", "started", None),
        ("apply", "failed", None),
    ]
    assert all("Asha Test" not in repr(e) for e in board.events("asha"))


async def test_a_replayed_step_is_published_and_not_run_again() -> None:
    board = LiveBoard()
    inner = MemoryStepRunner({"plan": {"action": "prepare"}})
    calls = 0

    async def plan() -> JsonDict:
        nonlocal calls
        calls += 1
        return {"action": "apply"}

    result = await LiveStepRunner(inner, board, "asha", "opp-1").run("plan", plan)
    assert result == {"action": "prepare"}
    assert calls == 0
    assert inner.replayed == ["plan"]


async def test_the_workflow_publishes_every_step_and_its_outcome(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    board = LiveBoard()
    steps = MemoryStepRunner()

    report = await JobWorkflow(replace(h.services(), live=board)).run("asha", opp.id, steps=steps)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    events = board.events("asha")
    started = [e.name for e in events if e.kind == "stage" and e.status == "started"]
    assert started == steps.executed  # the durable steps are exactly the same
    scored = [e for e in events if e.name.startswith("ats_round_") and e.status == "ok"]
    assert scored[0].score == pytest.approx(92.0)
    assert (events[-1].kind, events[-1].status) == ("done", "submitted")
    assert board.active("asha") is None
    assert all(sample_posting.description[:40] not in repr(e) for e in events)


async def test_without_a_board_nothing_changes(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    steps = MemoryStepRunner()
    report = await JobWorkflow(h.services()).run("asha", opp.id, steps=steps)
    assert report.status is JobRunStatus.SUBMITTED
    assert steps.executed
