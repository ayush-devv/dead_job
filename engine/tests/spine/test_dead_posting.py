"""Dead postings close themselves (self-sufficiency plan item 3): the detector only
takes clear phrases about the job or the page, never form text."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.contracts.adapters import ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import FailureKind
from snoozehire.contracts.jobs import JobPosting, LifecycleState, ParkInfo, ParkReason
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.spine.apply import MODEL_REPORT_LABEL
from snoozehire.spine.dead_posting import dead_posting_phrase
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow
from tests.spine.harness import Harness


@pytest.mark.parametrize(
    "text",
    [
        "This job has expired",
        "Sorry, this job posting has expired and is no longer accepting applications.",
        "The job you are looking for no longer exists.",
        "This position is no longer available",
        "The position has been filled.",
        "This role was filled",
        "We are no longer accepting applications for this role",
        "Page not found",
        "404 - Not Found",
        "HTTP 404 on the apply page",
        "error 404",
        "Job not found",
        "The requisition has been closed",
        "This job is closed",
        MODEL_REPORT_LABEL + "the posting page says the job has expired",
    ],
)
def test_clear_dead_posting_phrases_are_found(text: str) -> None:
    assert dead_posting_phrase(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        "not sure how to answer: Expired documents are not accepted",
        "not sure how to answer: Upload a passport that has not expired",
        "This option is no longer available",
        "the selected slot is no longer available",
        "Your session has expired, please sign in again",
        "your job application session has expired",
        "The link in your email has expired",
        "no Next or Submit control",
        "Error 4040 while saving",
        "Phone number +91 404 555 0101",
        "the apply run ended without submitting",
        "the apply run used its turn budget (T7)",
        "not sure how to answer: Please make sure the role field is filled",
        "not sure how to answer: Is this position closed to internal candidates?",
        "",
    ],
)
def test_form_text_and_engine_faults_are_not_dead_postings(text: str) -> None:
    assert dead_posting_phrase(text) is None


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


def _parked(reason: ParkReason, detail: str) -> ApplyOutcome:
    info = ParkInfo(reason=reason, detail=detail, step="apply")
    return ApplyOutcome(status=ApplyStatus.PARKED, reason=detail, park=info, adapter="tier2")


async def test_a_run_that_finds_a_dead_posting_closes_the_job(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(_parked(ParkReason.OTHER, MODEL_REPORT_LABEL + "This job has expired."))

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.CLOSED
    after = await h.state(opp.id)
    assert after.state is LifecycleState.SCREENED_CLOSED
    assert after.parked is None
    history = await h.store.history("asha", opp.id)
    assert "dead posting" in history[-1].reason
    assert [e.action for e in h.audit.events if e.action == "apply.dead_posting.closed"]


async def test_a_failed_run_on_a_404_closes_the_job(h: Harness, sample_posting: JobPosting) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(
        ApplyOutcome(
            status=ApplyStatus.FAILED,
            reason="the apply page answered HTTP 404",
            failure=FailureKind.PERMANENT,
        )
    )

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.CLOSED
    assert (await h.state(opp.id)).state is LifecycleState.SCREENED_CLOSED


@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        (ParkReason.LOW_CONFIDENCE, "not sure how to answer: Expired documents are not accepted"),
        (ParkReason.NEEDS_ANSWER, "no saved answer for: Has the position been filled before?"),
        (ParkReason.CAPTCHA, "this job has expired"),
    ],
)
async def test_form_text_and_member_parks_stay_parked(
    h: Harness, sample_posting: JobPosting, reason: ParkReason, detail: str
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(_parked(reason, detail))

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    after = await h.state(opp.id)
    assert after.parked is not None
    assert after.parked.reason is reason
    assert after.state is not LifecycleState.SCREENED_CLOSED
