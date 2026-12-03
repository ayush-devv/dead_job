"""CAPTCHA cool-down: a site that showed a check rests, then is tried again slower; the
engine never solves one (requirements §5.3). Synthetic sites only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from snoozehire.adapters.base import MODEL_REPORT_LABEL
from snoozehire.contracts.config import CapsConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    Opportunity,
    ParkInfo,
    ParkReason,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.spine.cooldown import SiteCooldowns, paced, revive_cooled, site_of
from tests.spine.harness import Harness

T0 = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
CAPS = CapsConfig()  # rests of 6 h then 24 h, strikes count for 7 days
SITE = "careers.globex.example"


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


def _posting(base: JobPosting, url: str, title: str = "Backend Engineer") -> JobPosting:
    """A separate job per URL (its own source reference, so the store keeps it apart)."""
    route = ApplyRoute(kind=ApplyRouteKind.EXTERNAL_PORTAL, url=url)
    refs = [SourceRef(source=SourceKind.TESTBED, source_job_id=url, url=url)]
    # The store matches jobs by company and title: a company per URL keeps them apart.
    company = "Employer " + url.split("//", 1)[1].replace("/", " ").replace(".", " ")
    update = {"apply_route": route, "title": title, "source_refs": refs, "company": company}
    return base.model_copy(update=update)


async def _parked(
    h: Harness,
    posting: JobPosting,
    at: datetime,
    reason: ParkReason = ParkReason.CAPTCHA,
    detail: str = "visible challenge: datadome",
) -> Opportunity:
    opp = await h.eligible(posting)
    await h.store.park("asha", opp.id, ParkInfo(reason=reason, detail=detail, parked_at=at))
    return await h.state(opp.id)


def test_each_check_rests_the_site_longer_then_the_engine_gives_up(tmp_path: Path) -> None:
    book = SiteCooldowns(tmp_path)
    assert book.status("asha", SITE, T0, CAPS).strikes == 0
    assert book.strike("asha", SITE, T0, "opp-1@a")
    assert not book.strike("asha", SITE, T0, "opp-1@a")  # one park counts once
    first = book.status("asha", SITE, T0 + timedelta(hours=1), CAPS)
    assert (first.strikes, first.until) == (1, T0 + timedelta(hours=6))
    assert first.resting(T0 + timedelta(hours=1))
    assert not first.resting(T0 + timedelta(hours=6, minutes=1))
    book.strike("asha", SITE, T0 + timedelta(hours=7), "opp-1@b")
    second = book.status("asha", SITE, T0 + timedelta(hours=8), CAPS)
    assert second.until == T0 + timedelta(hours=7 + 24)
    book.strike("asha", SITE, T0 + timedelta(days=2), "opp-1@c")
    third = book.status("asha", SITE, T0 + timedelta(days=2, hours=1), CAPS)
    assert third.gave_up  # more checks than rests: the member decides
    # A week without a check: the strikes drop off and the pace is normal again.
    later = book.status("asha", SITE, T0 + timedelta(days=10), CAPS)
    assert later.strikes == 0
    assert not later.resting(T0 + timedelta(days=10))
    assert book.visible_sites("asha") == {SITE}  # it opens in the visible window
    assert book.visible_sites("ravi") == set()


async def test_a_captcha_job_runs_again_after_the_rest_one_per_site(
    h: Harness, sample_posting: JobPosting, tmp_path: Path
) -> None:
    book = SiteCooldowns(tmp_path / "cooldowns")
    one = await _parked(h, _posting(sample_posting, f"https://{SITE}/jobs/1"), T0)
    two = await _parked(h, _posting(sample_posting, f"https://{SITE}/jobs/2", "SDE II"), T0)
    parked = [one, two]
    assert await revive_cooled(book, parked, "asha", CAPS, T0 + timedelta(hours=1)) == []
    ready = await revive_cooled(book, parked, "asha", CAPS, T0 + timedelta(hours=7))
    # Both parks were strikes (2 within the window: a 24 h rest from the second).
    assert ready == []
    ready = await revive_cooled(book, parked, "asha", CAPS, T0 + timedelta(hours=25))
    assert [o.id for o in ready] == [one.id]  # the slower pace: one job of the site


async def test_own_accounts_model_reports_and_questions_are_never_cooled(
    h: Harness, sample_posting: JobPosting, tmp_path: Path
) -> None:
    book = SiteCooldowns(tmp_path / "cooldowns")
    parked = [
        await _parked(h, _posting(sample_posting, "https://www.linkedin.com/jobs/view/1/"), T0),
        await _parked(
            h,
            _posting(sample_posting, "https://www.naukri.com/job-listings-x-1", "SDE III"),
            T0,
        ),
        await _parked(
            h,
            _posting(sample_posting, f"https://{SITE}/jobs/3", "Platform Engineer"),
            T0,
            detail=f"{MODEL_REPORT_LABEL}a captcha, it said",
        ),
        await _parked(
            h,
            _posting(sample_posting, f"https://{SITE}/jobs/4", "Data Engineer"),
            T0,
            reason=ParkReason.NEEDS_ANSWER,
        ),
    ]
    assert await revive_cooled(book, parked, "asha", CAPS, T0 + timedelta(days=1)) == []
    assert book.status("asha", SITE, T0 + timedelta(hours=1), CAPS).strikes == 0
    assert site_of(parked[0].posting) is None
    assert site_of(parked[1].posting) is None


async def test_due_jobs_skip_resting_sites_and_take_one_of_a_struck_site(
    h: Harness, sample_posting: JobPosting, tmp_path: Path
) -> None:
    book = SiteCooldowns(tmp_path / "cooldowns")
    resting = "jobs.initech.example"
    book.strike("asha", resting, T0, "x@1")
    book.strike("asha", SITE, T0 - timedelta(hours=8), "y@1")  # rested, still struck
    due = [
        await h.eligible(_posting(sample_posting, f"https://{resting}/jobs/1", "A")),
        await h.eligible(_posting(sample_posting, f"https://{SITE}/jobs/1", "B")),
        await h.eligible(_posting(sample_posting, f"https://{SITE}/jobs/2", "C")),
        await h.eligible(_posting(sample_posting, "https://boards.hooli.example/jobs/1", "D")),
        await h.eligible(_posting(sample_posting, "https://boards.hooli.example/jobs/2", "E")),
    ]
    kept = await paced(book, due, "asha", CAPS, T0 + timedelta(hours=1))
    assert [o.posting.title for o in kept] == ["B", "D", "E"]


def test_the_rests_are_configurable_and_bounded() -> None:
    assert CapsConfig(captcha_cooldown_hours=[2]).captcha_cooldown_hours == [2]
    assert CapsConfig(captcha_cooldown_hours=[]).captcha_cooldown_hours == []  # never retry
    with pytest.raises(ValueError, match="1-168"):
        CapsConfig(captcha_cooldown_hours=[0])


async def test_a_struck_site_gets_one_job_a_day_however_often_apply_runs(
    h: Harness, sample_posting: JobPosting, tmp_path: Path
) -> None:
    """Apply now runs after every search that finds jobs (every 30 minutes by day). The
    slower pace after a check is kept by time: one job of a struck site per day, not one
    per apply run."""
    book = SiteCooldowns(tmp_path / "cooldowns")
    book.strike("asha", SITE, T0 - timedelta(hours=8), "y@1")  # rested, still struck
    due = [
        await h.eligible(_posting(sample_posting, f"https://{SITE}/jobs/1", "B")),
        await h.eligible(_posting(sample_posting, f"https://{SITE}/jobs/2", "C")),
        await h.eligible(_posting(sample_posting, "https://boards.hooli.example/jobs/1", "D")),
    ]
    first = await paced(book, due, "asha", CAPS, T0)
    assert [o.posting.title for o in first] == ["B", "D"]
    half_hour = await paced(book, due[1:], "asha", CAPS, T0 + timedelta(minutes=30))
    assert [o.posting.title for o in half_hour] == ["D"]  # the struck site waits its turn
    next_day = await paced(book, due[1:], "asha", CAPS, T0 + timedelta(hours=24, minutes=1))
    assert [o.posting.title for o in next_day] == ["C", "D"]


async def test_a_rested_site_revives_one_job_a_day_not_one_per_run(
    h: Harness, sample_posting: JobPosting, tmp_path: Path
) -> None:
    book = SiteCooldowns(tmp_path / "cooldowns")
    one = await _parked(h, _posting(sample_posting, f"https://{SITE}/jobs/1"), T0)
    two = await _parked(h, _posting(sample_posting, f"https://{SITE}/jobs/2", "SDE II"), T0)
    # Two parks are two strikes: a 24 h rest; after it, one job of the site comes back.
    ready = await revive_cooled(book, [one, two], "asha", CAPS, T0 + timedelta(hours=25))
    assert [o.id for o in ready] == [one.id]
    await paced(book, ready, "asha", CAPS, T0 + timedelta(hours=25))  # it is started
    later = await revive_cooled(book, [two], "asha", CAPS, T0 + timedelta(hours=25, minutes=30))
    assert later == []  # the second waits a day, though apply runs again
