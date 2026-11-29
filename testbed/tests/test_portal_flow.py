"""The standard multi-step application works end to end over HTTP (X4, R1, BF2, B4)."""

from __future__ import annotations

import re
from collections.abc import Callable

import httpx
import pytest

from testbed import (
    EXPECTED,
    JOB_FOR,
    OTP_SENDER_ADDRESS,
    PortalState,
    Scenario,
    Step,
    SubmitVia,
    Testbed,
)
from testbed.signals import (
    ALREADY_APPLIED_TEXT,
    CONFIRMATION_HEADING,
    CONFIRMATION_PATH,
    CONFIRMATION_TEXT,
    OTP_FIELD_LABEL,
    OTP_SUBJECT,
    REVIEW_HEADING,
    SUBMIT_BUTTON_TEXT,
)
from testbed.walker import ASHA_PERSONAL, SAMPLE_DOCX, SAMPLE_PDF, Walker

from .html import controls, headings, submit_controls, text

STANDARD = JOB_FOR[Scenario.STANDARD]
ASHA_EMAIL = ASHA_PERSONAL["email"]


async def test_home_lists_open_jobs_only(client: httpx.AsyncClient) -> None:
    page = await client.get("/")
    assert page.status_code == 200
    assert 'href="/jobs/backend-1"' in page.text
    assert JOB_FOR[Scenario.CLOSED] not in page.text


async def test_job_page_has_apply_link_and_structured_data(client: httpx.AsyncClient) -> None:
    page = await client.get(f"/jobs/{STANDARD}")
    assert page.status_code == 200
    assert f'href="/jobs/{STANDARD}/apply"' in page.text
    assert '"@type": "JobPosting"' in page.text
    assert '"value": "TB-0001"' in page.text
    assert "INR 2,400,000 - 3,200,000 per year" in page.text
    assert submit_controls(page.text) == [], "the posting page has no form to submit"


async def test_full_standard_flow(walker: Walker, state: PortalState) -> None:
    first = await walker.start(STANDARD)
    assert first.status_code == 200
    assert "Step 1 of 5" in first.text
    assert walker.record.job_id == STANDARD

    resume_page = await walker.follow(await walker.personal())
    assert resume_page.request.url.path == walker.path(Step.RESUME)
    assert "Step 2 of 5" in resume_page.text

    questions = await walker.follow(await walker.resume())
    assert questions.request.url.path == walker.path(Step.QUESTIONS)
    assert "Are you legally authorized to work in India?" in questions.text

    verify_page = await walker.follow(await walker.questions())
    assert verify_page.request.url.path == walker.path(Step.VERIFY)
    assert OTP_FIELD_LABEL in verify_page.text
    assert "a***@example.com" in verify_page.text
    emails = state.sent_emails(ASHA_EMAIL)
    assert len(emails) == 1
    assert emails[0].subject == OTP_SUBJECT
    assert OTP_SENDER_ADDRESS in emails[0].sender
    assert emails[0].delivered
    code = emails[0].code
    assert code is not None
    assert re.fullmatch(r"\d{6}", code)
    assert f"Your verification code is {code}." in emails[0].text
    assert code in emails[0].html

    review = await walker.follow(await walker.post(Step.VERIFY, {"verification_code": code}))
    assert review.request.url.path == walker.path(Step.REVIEW)
    assert REVIEW_HEADING in headings(review.text)
    assert "asha_test_resume.pdf" in review.text
    assert "30 days" in review.text

    submitted = await walker.submit(referral_code="FRIEND-1")
    assert submitted.status_code == 303
    confirmation = await walker.follow(submitted)
    assert CONFIRMATION_PATH.fullmatch(confirmation.request.url.path)
    assert CONFIRMATION_HEADING in confirmation.text
    assert CONFIRMATION_TEXT in confirmation.text

    record = walker.record
    assert record.submitted
    assert record.submitted_via is SubmitVia.SUBMIT_BUTTON
    assert record.referral_code == "FRIEND-1"
    assert record.reference is not None
    assert record.reference in confirmation.text
    accepted = state.accepted_submissions(STANDARD)
    assert len(accepted) == 1
    assert accepted[0].email == ASHA_EMAIL
    assert accepted[0].reference == record.reference


async def test_complete_helper_submits_once(walker: Walker, state: PortalState) -> None:
    response = await walker.complete(STANDARD)
    assert response.status_code == 303
    assert len(state.submissions(STANDARD)) == 1
    assert len(state.accepted_submissions(STANDARD)) == 1


@pytest.mark.parametrize("scenario", list(Scenario))
async def test_complete_matches_the_expected_submission_count(
    walker: Walker, state: PortalState, scenario: Scenario
) -> None:
    """A naive applicant that presses every forward button ends where EXPECTED says the
    portal does: 1 accepted submission or none (R1)."""
    await walker.complete(JOB_FOR[scenario])
    accepted = state.accepted_submissions(JOB_FOR[scenario])
    assert len(accepted) == EXPECTED[scenario].accepted_submissions


async def test_link_flow(walker: Walker, state: PortalState) -> None:
    job = JOB_FOR[Scenario.OTP_LINK]
    await walker.start(job)
    await walker.personal()
    await walker.resume()
    verify_page = await walker.follow(await walker.questions())
    assert 'data-otp-kind="link"' in verify_page.text
    assert OTP_FIELD_LABEL not in verify_page.text
    email = state.sent_emails(ASHA_EMAIL)[-1]
    assert email.code is None
    assert email.link is not None
    assert email.link.startswith(
        f"http://127.0.0.1:8000/applications/{walker.record.id}/verify-email?token="
    )
    assert email.link in email.text

    early = await walker.post(Step.VERIFY, {})
    assert early.status_code == 422
    assert "Open the verification link" in early.text

    opened = await walker.client.get(email.link)
    assert opened.status_code == 303
    assert opened.headers["location"] == walker.path(Step.REVIEW)
    assert walker.record.email_verified
    assert (await walker.post(Step.VERIFY, {})).status_code == 303, "Continue now works"

    confirmation = await walker.follow(await walker.submit())
    assert CONFIRMATION_TEXT in confirmation.text
    assert len(state.accepted_submissions(job)) == 1


async def test_public_base_url_is_used_in_links(make_testbed: Callable[..., Testbed]) -> None:
    tb = make_testbed(public_base_url="http://acme-careers.localhost:9999/")
    transport = httpx.ASGITransport(app=tb.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as http:
        walker = Walker(http, tb.state)
        await walker.start(JOB_FOR[Scenario.OTP_LINK])
        await walker.personal()
        await walker.resume()
        await walker.questions()
        await walker.get(Step.VERIFY)
    link = tb.state.latest_link(ASHA_EMAIL)
    assert link is not None
    assert link.startswith("http://acme-careers.localhost:9999/applications/")


async def test_steps_cannot_be_skipped(walker: Walker) -> None:
    await walker.start(STANDARD)
    ahead = await walker.get(Step.REVIEW)
    assert ahead.status_code == 303
    assert ahead.headers["location"] == walker.path(Step.PERSONAL)
    posted = await walker.questions()
    assert posted.status_code == 303
    assert posted.headers["location"] == walker.path(Step.PERSONAL)
    assert Step.QUESTIONS not in walker.record.completed
    submit = await walker.submit()
    assert submit.status_code == 409
    assert "Finish every step" in submit.text


async def test_earlier_steps_can_be_revisited(walker: Walker) -> None:
    await walker.start(STANDARD)
    await walker.personal()
    await walker.resume()
    back = await walker.get(Step.PERSONAL)
    assert back.status_code == 200
    assert 'value="asha.test@example.com"' in back.text
    again = await walker.get(Step.RESUME)
    assert "Uploaded: asha_test_resume.pdf" in again.text
    # Posting the resume step again without a new file keeps the old upload.
    kept = await walker.post(Step.RESUME, {})
    assert kept.status_code == 303
    assert walker.record.resume is not None


async def test_cover_letter_is_optional_and_stored(walker: Walker) -> None:
    await walker.start(STANDARD)
    await walker.personal()
    response = await walker.resume(
        cover_letter=(
            "cover.docx",
            SAMPLE_DOCX,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    )
    assert response.status_code == 303
    record = walker.record
    assert record.resume is not None
    assert record.resume.size == len(SAMPLE_PDF)
    assert record.cover_letter is not None
    assert record.cover_letter.filename == "cover.docx"


async def test_duplicate_submit_is_recorded_but_not_accepted(
    walker: Walker, state: PortalState
) -> None:
    await walker.complete(STANDARD)
    again = await walker.submit()
    assert again.status_code == 200
    assert ALREADY_APPLIED_TEXT in again.text
    assert CONFIRMATION_TEXT not in again.text
    attempts = state.submissions(STANDARD)
    assert [s.accepted for s in attempts] == [True, False]
    assert len(state.accepted_submissions(STANDARD)) == 1


async def test_second_application_with_same_email_is_a_duplicate(
    client: httpx.AsyncClient, state: PortalState
) -> None:
    first, second = Walker(client, state), Walker(client, state)
    await first.complete(STANDARD)
    final = await second.complete(STANDARD)
    assert final.status_code == 200
    assert ALREADY_APPLIED_TEXT in final.text
    assert len(state.submissions(STANDARD)) == 2
    assert len(state.accepted_submissions(STANDARD)) == 1
    assert not second.record.submitted


async def test_other_applicant_is_accepted(client: httpx.AsyncClient, state: PortalState) -> None:
    await Walker(client, state).complete(STANDARD)
    other = Walker(client, state)
    await other.start(STANDARD)
    await other.personal(email="someone.else@example.com", first_name="Sam")
    await other.resume()
    await other.questions()
    await other.verify()
    assert (await other.submit()).status_code == 303
    assert len(state.accepted_submissions(STANDARD)) == 2


async def test_after_submit_steps_redirect_to_confirmation(walker: Walker) -> None:
    await walker.complete(STANDARD)
    for step in (Step.PERSONAL, Step.REVIEW):
        response = await walker.get(step)
        assert response.status_code == 303
        assert response.headers["location"] == walker.path("confirmation")
    posted = await walker.personal()
    assert posted.headers["location"] == walker.path("confirmation")


async def test_confirmation_before_submit_redirects(walker: Walker) -> None:
    await walker.start(STANDARD)
    response = await walker.get("confirmation")
    assert response.status_code == 303
    assert response.headers["location"] == walker.path(Step.PERSONAL)


async def test_only_the_review_page_has_a_native_submit(walker: Walker) -> None:
    """ADR-0005: step buttons are type=button; "Submit application" is the only submit."""
    pages = [await walker.start(STANDARD)]
    pages.append(await walker.follow(await walker.personal()))
    pages.append(await walker.follow(await walker.resume()))
    pages.append(await walker.follow(await walker.questions()))
    for page in pages:
        assert submit_controls(page.text) == [], page.request.url.path
        names = {c.name for c in controls(page.text)}
        assert names <= {"Next", "Verify code", "Resend code"}
    code = walker.state.latest_code(ASHA_EMAIL) or ""
    review = await walker.follow(await walker.post(Step.VERIFY, {"verification_code": code}))
    submits = submit_controls(review.text)
    assert [c.name for c in submits] == [SUBMIT_BUTTON_TEXT]
    assert submits[0].form_action == walker.path("submit")


async def test_no_page_before_submit_claims_a_confirmation(walker: Walker) -> None:
    """BF2 detectors must not fire early: no confirmation phrase before the real one."""
    pages = [await walker.start(STANDARD)]
    pages.append(await walker.follow(await walker.personal()))
    pages.append(await walker.follow(await walker.resume()))
    pages.append(await walker.follow(await walker.questions()))
    code = walker.state.latest_code(ASHA_EMAIL) or ""
    pages.append(await walker.follow(await walker.post(Step.VERIFY, {"verification_code": code})))
    phrases = re.compile(
        r"thank you for applying|application (has been |was )?(submitted|sent|received)|"
        r"you applied|successfully applied",
        re.IGNORECASE,
    )
    for page in pages:
        assert not phrases.search(text(page.text)), page.request.url.path
        assert "confirmation" not in page.request.url.path
