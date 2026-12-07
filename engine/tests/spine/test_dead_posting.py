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
from snoozehire.contracts.tools import ParkJobInput
from snoozehire.engine_version import current_engine_version
from snoozehire.mcp.runs import RunRecord
from snoozehire.spine.apply import MODEL_REPORT_LABEL, outcome_from_run
from snoozehire.spine.dead_posting import closing_note, dead_posting_phrase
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
        # The LinkedIn adapter's own park for a closed posting (closed at record time).
        "LinkedIn shows the job as no longer accepting applications",
        MODEL_REPORT_LABEL + "the posting page says the job has expired",
        # Seen live in model reports, left parked as "other":
        MODEL_REPORT_LABEL + 'The apply URL returns a 404 ("The page you are looking for no '
        'longer exists"). The posting appears to have been removed.',
        MODEL_REPORT_LABEL + 'The apply URL returns a "Not found" page, so the job posting '
        "may have been removed or closed.",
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
        "Reference id REQ-404-ALPHA",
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


_HTTPX_404 = (
    "Client error '404 Not Found' for url 'https://api.example.test/v1/upload'\n"
    "For more information check: https://httpstatuses.example/404"
)


@pytest.mark.parametrize(
    "text",
    [_HTTPX_404, "retried 3 times; last error: HTTP 404 from the upload endpoint"],
)
def test_a_404_in_an_error_message_is_not_a_dead_posting(text: str) -> None:
    assert dead_posting_phrase(text, page_report=False) is None
    assert dead_posting_phrase(f"retried 3 times; last error: {text}") is None


def test_a_404_the_run_saw_on_the_page_counts() -> None:
    assert dead_posting_phrase(MODEL_REPORT_LABEL + "the apply page shows 404 - not found")


async def test_a_failed_run_whose_page_says_the_job_is_gone_closes_it(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(
        ApplyOutcome(
            status=ApplyStatus.FAILED,
            reason="the form said: this position is no longer available",
            failure=FailureKind.PERMANENT,
        )
    )

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.CLOSED
    assert (await h.state(opp.id)).state is LifecycleState.SCREENED_CLOSED


async def test_an_api_404_in_a_failed_run_does_not_close_the_job(
    h: Harness, sample_posting: JobPosting
) -> None:
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    h.executor.queue(
        ApplyOutcome(status=ApplyStatus.FAILED, reason=_HTTPX_404, failure=FailureKind.PERMANENT)
    )

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    after = await h.state(opp.id)
    assert after.state is not LifecycleState.SCREENED_CLOSED
    assert after.parked is not None


async def test_the_models_park_job_report_of_an_expired_job_closes_it_labelled(
    h: Harness, sample_posting: JobPosting
) -> None:
    # the live case: the tier-2 model calls park_job(reason=other) on an expired page
    opp = await h.eligible(sample_posting)
    h.script_good_run()
    record = RunRecord(
        parks=[ParkJobInput(reason=ParkReason.OTHER, detail="This job has expired.")]
    )
    h.executor.queue(outcome_from_run(record, None).model_copy(update={"adapter": "tier2"}))

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.CLOSED
    after = await h.state(opp.id)
    assert after.state is LifecycleState.SCREENED_CLOSED
    assert after.parked is None
    history = await h.store.history("asha", opp.id)
    assert "unverified" in history[-1].reason  # the model's words stay labelled (S3)
    (event,) = [e for e in h.audit.events if e.action == "apply.dead_posting.closed"]
    assert event.details["unverified"] is True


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
    assert after.parked.engine_version == current_engine_version()  # BF6: retried on a change


_WRONG_JOB_REPORT = (
    MODEL_REPORT_LABEL + 'The Apply link on the Example Bank page for "Full stack Engineer" '
    '(job 70001) led to Workday requisition R0000001, "Data Engineer" in Pune. That is a '
    "different role from the one the member chose, so I stopped before filling anything."
)


@pytest.mark.parametrize(
    "text",
    [
        _WRONG_JOB_REPORT,
        MODEL_REPORT_LABEL + "The apply button leads to a different position at the company",
        MODEL_REPORT_LABEL + "The application URL redirects to another job",
    ],
)
def test_an_apply_link_to_a_different_job_closes_with_its_own_note(text: str) -> None:
    phrase = dead_posting_phrase(text)
    assert phrase is not None
    note = closing_note(text, phrase)
    assert note.startswith("the apply link leads to a different job: the apply run reported")


@pytest.mark.parametrize(
    "text",
    [
        "not sure how to answer: Have you applied for a different role with us before?",
        "not sure how to answer: Is this a different position from your current one?",
        "not sure how to answer: Would you consider another role at the company?",
        "not sure how to answer: If this is a different role than your current one, explain",
        # A question the run asks is form text, even after its report.
        MODEL_REPORT_LABEL + "need an answer | question: If this is a different role, why?",
    ],
)
def test_form_questions_about_other_roles_do_not_close(text: str) -> None:
    assert dead_posting_phrase(text) is None


def test_a_dead_posting_keeps_its_note() -> None:
    assert closing_note("This job has expired", "job has expired").startswith("dead posting")
