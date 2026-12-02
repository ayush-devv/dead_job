"""Queue lanes (S1, TM7), run windows (H10) and the provenance store (C10)."""

from __future__ import annotations

from datetime import UTC, datetime, time
from pathlib import Path

import pytest

from snoozehire.contracts.config import RunWindow, ServerConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import ApplyRoute, ApplyRouteKind, JobPosting, PortalKind
from snoozehire.contracts.resume import (
    EvaluationReport,
    FabricationCheck,
    IterationRecord,
    LoopStopReason,
    OutputFormat,
    Provenance,
    ResumeArtifact,
    ScoreReport,
    TailoredResume,
)
from snoozehire.spine.ats_loop import jd_sha256
from snoozehire.spine.lanes import Lane, QueueLimits, dedup_key, lane_for, partition_key
from snoozehire.spine.provenance import FileProvenanceStore
from snoozehire.spine.windows import next_window_start, seconds_until_window, window_open

# --------------------------------------------------------------------------- lanes


@pytest.mark.parametrize(
    ("route", "lane"),
    [
        (ApplyRoute(kind=ApplyRouteKind.LINKEDIN_EASY_APPLY), Lane.LINKEDIN),
        (
            ApplyRoute(kind=ApplyRouteKind.EXTERNAL_PORTAL, portal=PortalKind.LINKEDIN),
            Lane.LINKEDIN,
        ),
        (
            ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL, url="https://www.linkedin.com/jobs/view/1"
            ),
            Lane.LINKEDIN,
        ),
        (
            ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL, url="https://notlinkedin.com.example/x"
            ),
            Lane.PORTAL,
        ),
        (
            ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL,
                url="https://boards.greenhouse.io/acme/1",
                portal=PortalKind.GREENHOUSE,
            ),
            Lane.PORTAL,
        ),
        (
            ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL,
                url="https://www.naukri.com/job-listings-backend-globex-pune-1-to-3-years-1",
                portal=PortalKind.NAUKRI,
            ),
            Lane.NAUKRI,
        ),
    ],
)
def test_lane_for(sample_posting: JobPosting, route: ApplyRoute, lane: Lane) -> None:
    assert lane_for(sample_posting.model_copy(update={"apply_route": route})) is lane


def test_partition_and_dedup_keys() -> None:
    assert partition_key("asha", Lane.LINKEDIN, "opp-1") == "asha:linkedin"
    assert partition_key("asha", Lane.LINKEDIN, "opp-2") == "asha:linkedin"
    assert partition_key("asha", Lane.PORTAL, "opp-1") != partition_key(
        "asha", Lane.PORTAL, "opp-2"
    )
    assert partition_key("ravi", Lane.LINKEDIN, "opp-1") != "asha:linkedin"
    # One Naukri job at a time per member (paced Apply clicks, S1).
    assert partition_key("asha", Lane.NAUKRI, "opp-1") == "asha:naukri"
    assert partition_key("asha", Lane.NAUKRI, "opp-2") == "asha:naukri"
    assert dedup_key("asha", "opp-1") == "asha:opp-1"


def test_queue_limits_from_server_config() -> None:
    assert QueueLimits.from_server(ServerConfig()) == QueueLimits(3, 1)
    assert QueueLimits.from_server(ServerConfig(server_concurrency=5)).server_concurrency == 5


# --------------------------------------------------------------------------- windows


OVERNIGHT = RunWindow(
    start=time(23, 0), end=time(6, 0), timezone="Asia/Kolkata", days=[0, 1, 2, 3, 4]
)


def test_no_window_is_always_open(asha_config: SnoozeHireConfig) -> None:
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    assert window_open(asha_config, now)
    assert seconds_until_window(asha_config, now) == 0.0


def test_overnight_window(asha_config: SnoozeHireConfig) -> None:
    config = asha_config.model_copy(update={"run_window": OVERNIGHT})
    monday_evening = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)  # 17:30 IST Monday
    assert not window_open(config, monday_evening)
    start = next_window_start(OVERNIGHT, monday_evening)
    assert start == datetime(2026, 11, 30, 17, 30, tzinfo=UTC)  # 23:00 IST
    assert seconds_until_window(config, monday_evening) == pytest.approx(5.5 * 3600)
    assert window_open(config, datetime(2026, 11, 30, 20, 0, tzinfo=UTC))  # 01:30 IST Tue


def test_window_skips_days_off() -> None:
    friday_noon = datetime(2026, 12, 4, 6, 30, tzinfo=UTC)  # 12:00 IST Friday
    start = next_window_start(OVERNIGHT, friday_noon)
    assert start.astimezone(UTC) == datetime(2026, 12, 4, 17, 30, tzinfo=UTC)
    saturday_noon = datetime(2026, 12, 5, 6, 30, tzinfo=UTC)
    monday = next_window_start(OVERNIGHT, saturday_noon)
    assert monday == datetime(2026, 12, 7, 17, 30, tzinfo=UTC)


def test_open_window_starts_now() -> None:
    inside = datetime(2026, 11, 30, 20, 0, tzinfo=UTC)
    assert next_window_start(OVERNIGHT, inside) == inside


# --------------------------------------------------------------------------- provenance


def _provenance(path: str) -> Provenance:
    resume = TailoredResume(member_id="asha", fact_bank_version=1, iteration=1)
    artifact = ResumeArtifact(path=path, sha256="b" * 64, format=OutputFormat.PDF, page_count=1)
    record = IterationRecord(
        iteration=1,
        resume=resume,
        ats=ScoreReport(total=88.0),
        evaluation=EvaluationReport(score=90.0),
        fabrication=FabricationCheck(passed=True),
        combined_score=88.6,
        artifact=artifact,
    )
    return Provenance(
        member_id="asha",
        opportunity_id="opp-1",
        fact_bank_version=1,
        jd_sha256=jd_sha256("the JD"),
        iterations=[record],
        chosen_iteration=1,
        stop_reason=LoopStopReason.MAX_ITERATIONS,
        artifact=artifact,
    )


async def test_provenance_round_trip(tmp_path: Path) -> None:
    store = FileProvenanceStore(tmp_path)
    assert await store.get("asha", "opp-1") is None
    saved = await store.save(_provenance(str(tmp_path / "r.pdf")), "the JD")
    assert saved.jd_path is not None
    assert saved.jd_path.endswith(f"{jd_sha256('the JD')}.txt")
    loaded = await store.get("asha", "opp-1")
    assert loaded == saved
    assert await store.get("ravi", "opp-1") is None  # another member's folder (TM2)


async def test_provenance_rejects_unsafe_ids(tmp_path: Path) -> None:
    store = FileProvenanceStore(tmp_path)
    with pytest.raises(ValueError, match="unsafe"):
        await store.get("..", "opp-1")
