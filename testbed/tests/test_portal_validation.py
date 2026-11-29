"""The portal validates like a real one: bad input, expired codes, stale tokens (X4, B4)."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from testbed import JOB_FOR, PortalState, Scenario, Step, Testbed
from testbed.walker import ASHA_PERSONAL, SAMPLE_PDF, Walker

from .conftest import BASE_URL, FakeClock

STANDARD = JOB_FOR[Scenario.STANDARD]
EMAIL = ASHA_PERSONAL["email"]


async def _at_verify(walker: Walker) -> str:
    await walker.start(STANDARD)
    await walker.personal()
    await walker.resume()
    await walker.questions()
    page = await walker.get(Step.VERIFY)
    assert page.status_code == 200
    code = walker.state.latest_code(EMAIL)
    assert code is not None
    return code


def _wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


async def test_unknown_application_and_step_are_404(
    walker: Walker, client: httpx.AsyncClient
) -> None:
    assert (await client.get("/applications/nope/personal")).status_code == 404
    assert (await client.post("/applications/nope/personal", data={})).status_code == 404
    assert (await client.post("/applications/nope/submit", data={})).status_code == 404
    assert (await client.get("/applications/nope/confirmation")).status_code == 404
    assert (await client.get("/applications/nope/verify-email?token=x")).status_code == 404
    assert (await client.post("/applications/nope/verify/resend", data={})).status_code == 404
    await walker.start(STANDARD)
    assert (await walker.get("no-such-step")).status_code == 404
    assert (await walker.get(Step.SECURITY_CHECK)).status_code == 404, "not a step of this job"
    assert (await walker.post("no-such-step", {})).status_code == 404


async def test_unknown_job_cannot_be_applied_to(client: httpx.AsyncClient) -> None:
    response = await client.get("/jobs/no-such-job/apply")
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("first_name", "", "Enter your first name."),
        ("last_name", "", "Enter your last name."),
        ("city", "", "Enter your current city."),
        ("first_name", "x" * 101, "Use 100 characters or fewer."),
        ("email", "not-an-email", "Enter a valid email address."),
        ("phone", "call me", "Enter a valid phone number."),
        ("linkedin_url", "linkedin/asha", "Enter a full URL starting with https://."),
    ],
)
async def test_personal_step_errors(walker: Walker, field: str, value: str, message: str) -> None:
    await walker.start(STANDARD)
    response = await walker.personal(**{field: value})
    assert response.status_code == 422
    assert message in response.text
    assert f'id="{field}-error"' in response.text
    assert 'aria-invalid="true"' in response.text
    assert Step.PERSONAL not in walker.record.completed


async def test_errors_keep_the_typed_values(walker: Walker) -> None:
    await walker.start(STANDARD)
    response = await walker.personal(email="bad")
    assert 'value="Asha"' in response.text
    assert 'value="bad"' in response.text


@pytest.mark.parametrize(
    ("filename", "content", "message"),
    [
        ("resume.txt", b"plain text", "Upload a PDF or DOCX file."),
        ("resume.pdf", b"", "The file is empty."),
        ("resume.pdf", b"GIF89a not a pdf", "The file does not look like a PDF document."),
        ("resume.docx", b"%PDF-1.4 wrong type", "The file does not look like a DOCX document."),
    ],
)
async def test_resume_upload_is_checked(
    walker: Walker, filename: str, content: bytes, message: str
) -> None:
    await walker.start(STANDARD)
    await walker.personal()
    response = await walker.resume(content=content, filename=filename)
    assert response.status_code == 422
    assert message in response.text
    assert walker.record.resume is None


async def test_resume_is_required(walker: Walker) -> None:
    await walker.start(STANDARD)
    await walker.personal()
    response = await walker.post(Step.RESUME, {})
    assert response.status_code == 422
    assert "Upload your resume" in response.text


async def test_upload_size_limit(make_testbed: Callable[..., Testbed]) -> None:
    tb = make_testbed(max_upload_bytes=64)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tb.app), base_url=BASE_URL
    ) as http:
        walker = Walker(http, tb.state)
        await walker.start(STANDARD)
        await walker.personal()
        response = await walker.resume(content=SAMPLE_PDF + b"x" * 64)
        assert response.status_code == 422
        assert "The file is too large." in response.text


async def test_upload_filename_is_reduced_to_its_base_name(walker: Walker) -> None:
    await walker.start(STANDARD)
    await walker.personal()
    await walker.resume(filename="C:\\Users\\asha\\resume.pdf")
    record = walker.record
    assert record.resume is not None
    assert record.resume.filename == "resume.pdf"


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("work_authorization", "", "Choose Yes or No."),
        ("needs_sponsorship", "Maybe", "Choose Yes or No."),
        ("notice_period", "", "Choose your notice period."),
        ("years_experience", "four", "Enter a number of years."),
        ("years_experience", "51", "Enter a number between 0 and 50."),
        ("expected_salary", "9" * 51, "Use 50 characters or fewer."),
        ("gender", "Other", "Choose one of the options."),
    ],
)
async def test_question_errors(walker: Walker, field: str, value: str, message: str) -> None:
    await walker.start(STANDARD)
    await walker.personal()
    await walker.resume()
    response = await walker.questions(**{field: value})
    assert response.status_code == 422
    assert message in response.text


async def test_wrong_code_then_lockout(walker: Walker, testbed: Testbed) -> None:
    code = await _at_verify(walker)
    attempts = testbed.settings.otp_max_attempts
    for _ in range(attempts - 1):
        response = await walker.post(Step.VERIFY, {"verification_code": _wrong(code)})
        assert response.status_code == 422
        assert "That code is not correct." in response.text
    last = await walker.post(Step.VERIFY, {"verification_code": _wrong(code)})
    assert "Too many attempts" in last.text
    locked = await walker.post(Step.VERIFY, {"verification_code": code})
    assert locked.status_code == 422, "even the right code is refused after the lockout"
    assert "Too many attempts" in locked.text
    record = walker.record
    assert record.otp is not None
    assert record.otp.attempts == attempts
    assert not record.email_verified


async def test_code_with_spaces_is_accepted(walker: Walker) -> None:
    code = await _at_verify(walker)
    response = await walker.post(Step.VERIFY, {"verification_code": f"{code[:3]} {code[3:]}"})
    assert response.status_code == 303
    assert walker.record.email_verified


async def test_code_expires(walker: Walker, clock: FakeClock, testbed: Testbed) -> None:
    code = await _at_verify(walker)
    clock.advance(testbed.settings.otp_ttl_s + 1)
    response = await walker.post(Step.VERIFY, {"verification_code": code})
    assert response.status_code == 422
    assert "This code has expired." in response.text


async def test_resend_replaces_the_code(walker: Walker, state: PortalState) -> None:
    old = await _at_verify(walker)
    resent = await walker.post("verify/resend", {})
    assert resent.status_code == 303
    assert resent.headers["location"] == walker.path(Step.VERIFY)
    new = state.latest_code(EMAIL)
    assert new is not None
    assert len(state.sent_emails(EMAIL)) == 2
    record = walker.record
    assert record.otp is not None
    assert record.otp.sends == 2
    assert record.otp.attempts == 0
    if new != old:
        stale = await walker.post(Step.VERIFY, {"verification_code": old})
        assert stale.status_code == 422, "the old code stops working"
    assert (await walker.post(Step.VERIFY, {"verification_code": new})).status_code == 303


async def test_resend_limit(walker: Walker, testbed: Testbed) -> None:
    await _at_verify(walker)
    for _ in range(testbed.settings.otp_max_sends - 1):
        assert (await walker.post("verify/resend", {})).status_code == 303
    refused = await walker.post("verify/resend", {})
    assert refused.status_code == 429
    assert "too many codes" in refused.text


async def test_resend_needs_the_verify_step(walker: Walker) -> None:
    await walker.start(STANDARD)
    response = await walker.post("verify/resend", {})
    assert response.status_code == 303
    assert response.headers["location"] == walker.path(Step.PERSONAL)


async def test_verify_without_a_code_sent(walker: Walker) -> None:
    await walker.start(STANDARD)
    await walker.personal()
    await walker.resume()
    await walker.questions()
    # POST before the page (and so the email) was ever shown.
    response = await walker.post(Step.VERIFY, {"verification_code": "123456"})
    assert response.status_code == 422
    assert "Request a verification code first." in response.text


async def test_changing_the_email_needs_a_new_verification(walker: Walker) -> None:
    code = await _at_verify(walker)
    await walker.post(Step.VERIFY, {"verification_code": code})
    assert walker.record.email_verified
    await walker.personal(email="asha.other@example.com")
    record = walker.record
    assert not record.email_verified
    assert record.otp is None
    assert Step.VERIFY not in record.completed
    review = await walker.get(Step.REVIEW)
    assert review.headers["location"] == walker.path(Step.VERIFY)


async def test_same_email_keeps_the_verification(walker: Walker) -> None:
    code = await _at_verify(walker)
    await walker.post(Step.VERIFY, {"verification_code": code})
    await walker.personal(city="Hyderabad")
    assert walker.record.email_verified


async def test_stale_form_token_is_refused(walker: Walker) -> None:
    await walker.start(STANDARD)
    response = await walker.post(Step.PERSONAL, {"first_name": "Asha"}, token="stale")
    assert response.status_code == 400
    assert "This form has expired" in response.text
    assert Step.PERSONAL not in walker.record.completed
    assert (await walker.post("submit", {}, token="stale")).status_code == 400
    assert (await walker.post("verify/resend", {}, token="stale")).status_code == 303


async def test_review_step_cannot_be_posted_as_a_step(walker: Walker) -> None:
    code = await _at_verify(walker)
    await walker.post(Step.VERIFY, {"verification_code": code})
    response = await walker.post(Step.REVIEW, {})
    assert response.status_code == 422
    assert "Use the Submit application button" in response.text
    assert not walker.record.submitted


async def test_link_errors(walker: Walker, clock: FakeClock, testbed: Testbed) -> None:
    await walker.start(JOB_FOR[Scenario.OTP_LINK])
    await walker.personal()
    await walker.resume()
    await walker.questions()
    await walker.get(Step.VERIFY)
    link = walker.state.latest_link(EMAIL)
    assert link is not None
    bad = await walker.client.get(walker.path("verify-email") + "?token=wrong")
    assert bad.status_code == 400
    assert "not valid" in bad.text
    assert (await walker.client.get(walker.path("verify-email"))).status_code == 400
    clock.advance(testbed.settings.otp_ttl_s + 1)
    expired = await walker.client.get(link)
    assert expired.status_code == 400
    assert "has expired" in expired.text
    assert not walker.record.email_verified


async def test_code_link_on_a_code_job_is_invalid(walker: Walker) -> None:
    await _at_verify(walker)
    response = await walker.client.get(walker.path("verify-email") + "?token=x")
    assert response.status_code == 400


async def test_unknown_paths_get_an_html_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/definitely/not/here")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "Job not found" in response.text


async def test_wrong_method_is_not_a_404(client: httpx.AsyncClient) -> None:
    response = await client.post("/jobs/backend-1", data={})
    assert response.status_code == 405
