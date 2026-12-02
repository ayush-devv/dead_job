"""Naukri pieces without a browser: walls, the posting check, confirmations, the offsite
move and the waiting questions (synthetic data)."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.browser.confirm import detect_confirmation
from snoozehire.browser.posting import HttpPostingChecker
from snoozehire.browser.walls import WallKind, detect_wall, raise_for_wall
from snoozehire.contracts.errors import BudgetExceeded
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    PortalKind,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import BudgetKind
from snoozehire.profile import WaitingQuestions
from snoozehire.spine.apply import offsite_job
from tests.browser.helpers import make_job

JOB = "https://www.naukri.com/job-listings-backend-engineer-globex-pune-1-to-3-years-123456789"


def _wall(text: str) -> WallKind | None:
    signal = detect_wall(JOB, text, naukri=True)
    return signal.kind if signal is not None else None


def test_naukris_daily_limit_waits_for_tomorrow() -> None:
    assert _wall("Daily quota of jobs exceeded") is WallKind.DAILY_LIMIT
    assert _wall("Your daily quota has been expired.") is WallKind.DAILY_LIMIT
    with pytest.raises(BudgetExceeded) as raised:
        raise_for_wall(detect_wall(JOB, "Daily quota of jobs exceeded", naukri=True), source="x")
    assert raised.value.kind is BudgetKind.NAUKRI_APPLICATIONS_PER_DAY


def test_naukri_warnings_are_account_warnings_only_on_naukri() -> None:
    assert _wall("We noticed unusual activity on your account.") is WallKind.ACCOUNT_WARNING
    long_jd = "We value clean code. " * 200 + "Flag unusual activity in logs."
    assert _wall(long_jd) is None  # a job description mentioning it is no wall
    assert detect_wall(JOB, "Daily quota of jobs exceeded") is None  # not on Naukri


def test_the_posting_check_never_fetches_naukri() -> None:
    """Naukri is read only in the member's own browser (a plain fetch meets its bot
    defences and is not paced); its jobs skip the BF1 fetch, like LinkedIn's."""
    posting = JobPosting(
        title="Backend Engineer",
        company="Globex",
        description="Python.",
        apply_route=ApplyRoute(
            kind=ApplyRouteKind.EXTERNAL_PORTAL, url=JOB, portal=PortalKind.NAUKRI
        ),
        source_refs=[SourceRef(source=SourceKind.TESTBED, source_job_id="1")],
    )
    assert HttpPostingChecker(live=True).url_for(posting) is None


def test_naukris_confirmation_page() -> None:
    page = "https://www.naukri.com/myapply/saveApply?strJobsarr=[123456789]"
    assert detect_confirmation(page, "Apply Confirmation", portal=PortalKind.NAUKRI)
    text = 'Apply Confirmation Applied to "Backend Engineer" Globex'
    assert detect_confirmation(JOB, text, portal=PortalKind.NAUKRI)
    assert (
        detect_confirmation(JOB, "Thank you for your responses.", portal=PortalKind.NAUKRI) is None
    )


def test_apply_on_company_site_never_moves_back_to_a_board(tmp_path: Path) -> None:
    job = make_job(JOB, tmp_path, portal=PortalKind.NAUKRI)
    assert offsite_job(job, "https://www.naukri.com/job-listings-other-1") is None
    moved = offsite_job(job, "https://careers.globex.example/jobs/backend")
    assert moved is not None
    assert moved.apply_url == "https://careers.globex.example/jobs/backend"
    assert "www.naukri.com" not in moved.allowed_hosts


def test_waiting_questions_are_kept_once_and_dropped_when_answered(tmp_path: Path) -> None:
    store = WaitingQuestions(tmp_path)
    store.add("asha", "Describe your favourite side project in one line", "Globex (Naukri)")
    store.add("asha", "What is your notice period?", "Initech (Naukri)")
    store.add("asha", "Describe your favourite side project in one line?", "Hooli (Naukri)")
    kept = store.load("asha")
    assert [w.where for w in kept] == ["Hooli (Naukri)", "Initech (Naukri)"]  # newest first
    assert store.remove("asha", "What is your notice period")
    assert not store.remove("asha", "What is your notice period")
    assert [w.question for w in store.load("asha")] == [
        "Describe your favourite side project in one line?"
    ]
    assert store.load("someone-else") == []
