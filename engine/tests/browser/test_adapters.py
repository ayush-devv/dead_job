"""Tier-1 adapters against offline portal fixtures (X2, X4, A3-A7, B1, B5, B6, BF7, BF11, S1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import SecretStr

from snoozehire.adapters import (
    AshbyAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    LinkedInEasyApplyAdapter,
    LocalTestbedAdapter,
    ShortLinkAdapter,
    WorkdayAdapter,
    run_apply,
)
from snoozehire.adapters.base import AppliesOffsite, BaseFormAdapter
from snoozehire.adapters.fields import question_key
from snoozehire.contracts.adapters import ApplyAdapter, ApplyContext, ApplyJob, ApplyStatus
from snoozehire.contracts.connectors import PortalAccount, SecretRef
from snoozehire.contracts.errors import AlreadyApplied, FailureKind
from snoozehire.contracts.jobs import JobPosting, ParkReason, PortalKind
from snoozehire.contracts.policy import BudgetKind, IdempotencyKey
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact
from snoozehire.contracts.tools import OtpKind
from tests.browser.conftest import ASHA_ANSWERS, Harness, browser_settings
from tests.browser.helpers import MEMBER, OTP_CODE, PASSWORD, FakeMail, StaticAccounts
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import FakeSession

pytestmark = pytest.mark.slow


async def _run(
    harness: Harness,
    adapter: ApplyAdapter,
    path: str,
    *,
    portal: PortalKind,
    answers: dict[str, str] | None = None,
    **open_kw: Any,
) -> tuple[ApplyStatus, Any, Any]:
    session = await harness.open(path, portal=portal, **open_kw)
    ctx = ApplyContext(
        job=session.job,
        session=session,
        answers=StaticAnswerProvider(answers if answers is not None else ASHA_ANSWERS),
        policy=harness.policy,
    )
    outcome = await run_apply(adapter, ctx)
    return outcome.status, outcome, session


async def test_greenhouse_end_to_end(harness: Harness) -> None:
    status, outcome, session = await _run(
        harness, GreenhouseAdapter(), "portals/greenhouse/apply.html", portal=PortalKind.GREENHOUSE
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert outcome.confirmation_text
    posts = harness.site.state.posts("/portals/greenhouse/applications")
    assert len(posts) == 1
    body = posts[0].body.decode("latin-1")
    assert "Asha" in body
    assert "asha_test_resume.pdf" in body
    # The honeypot stays empty: its multipart part has no value.
    assert 'name="job_application[honeypot]"\r\n\r\n\r\n' in body
    assert session.submit_status is ApplyStatus.SUBMITTED


async def test_greenhouse_parks_on_unknown_required_question(harness: Harness) -> None:
    answers = {k: v for k, v in ASHA_ANSWERS.items() if k != "notice_period"}
    status, outcome, _ = await _run(
        harness,
        GreenhouseAdapter(),
        "portals/greenhouse/apply.html",
        portal=PortalKind.GREENHOUSE,
        answers=answers,
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.NEEDS_ANSWER
    assert "notice period" in outcome.park.detail.lower()
    assert harness.site.state.posts("/portals/greenhouse/applications") == []


async def test_greenhouse_picks_react_select_options(harness: Harness) -> None:
    """Seen live (Bloomreach on job-boards.greenhouse.io): the answers were typed into
    react-select questions whose lists stay shut while typing, no option was ever
    picked, and Submit was refused with the required questions empty."""
    session = await harness.open(
        "portals/greenhouse/react_select.html", portal=PortalKind.GREENHOUSE
    )
    ctx = ApplyContext(
        job=session.job,
        session=session,
        answers=StaticAnswerProvider(ASHA_ANSWERS),
        policy=harness.policy,
    )
    report = await GreenhouseAdapter().fill(ctx)
    assert report.ready_to_submit, report
    assert await session.page.input_value("input[name=location]") == "Pune, Maharashtra, India"
    assert await session.page.input_value("input[name=question_9001]") == "No"


async def test_sensitive_field_is_a_hard_stop(harness: Harness) -> None:
    status, outcome, session = await _run(
        harness,
        GreenhouseAdapter(),
        "portals/greenhouse/sensitive.html",
        portal=PortalKind.GREENHOUSE,
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SENSITIVE_FIELD
    assert await session.page.input_value("#street") == ""
    assert harness.site.state.posts("/portals/greenhouse/applications") == []


async def test_lever_end_to_end(harness: Harness) -> None:
    status, outcome, _session = await _run(
        harness, LeverAdapter(), "portals/lever/posting.html", portal=PortalKind.LEVER
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    posts = harness.site.state.posts("/portals/lever/apply")
    assert len(posts) == 1
    body = posts[0].body.decode("latin-1")
    assert "Pune" in body
    assert "open to Pune" not in body
    assert "thanks" in (outcome.confirmation_url or "")


async def test_ashby_end_to_end(harness: Harness) -> None:
    status, outcome, _session = await _run(
        harness, AshbyAdapter(), "portals/ashby/application.html", portal=PortalKind.ASHBY
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert "successfully submitted" in (outcome.confirmation_text or "")


async def test_ashby_blocked_upload_parks(harness: Harness) -> None:
    status, outcome, _ = await _run(
        harness,
        AshbyAdapter(),
        "portals/ashby/application.html?uploadfails=1",
        portal=PortalKind.ASHBY,
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.UPLOAD_BLOCKED


async def test_workday_end_to_end(harness: Harness) -> None:
    status, outcome, session = await _run(
        harness, WorkdayAdapter(), "portals/workday/job.html", portal=PortalKind.WORKDAY
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert "jobTasks/completed/application" in (outcome.confirmation_url or "")
    page = session.page
    assert await page.text_content("#source--source") == "LinkedIn"
    assert await page.input_value("#beecatcher") == ""


async def test_workday_waits_for_a_late_apply_button(harness: Harness) -> None:
    """Seen live: the Apply button was drawn after the page was read and nine jobs parked
    on the job description as "no Next or Submit control"."""
    status, outcome, _ = await _run(
        harness, WorkdayAdapter(), "portals/workday/job.html?late=1", portal=PortalKind.WORKDAY
    )
    assert status is ApplyStatus.SUBMITTED, outcome


async def test_workday_live_my_information(harness: Harness) -> None:
    """Live Workday: search-input pickers (one nested under a category), digits-only
    phone number and an optional Extension left empty (seen live: the step looped)."""
    status, outcome, session = await _run(
        harness, WorkdayAdapter(), "portals/workday/job.html?live=1", portal=PortalKind.WORKDAY
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert await session.page.input_value("#phoneNumber--extension") == ""


async def test_workday_sign_in_needs_an_account(harness: Harness) -> None:
    status, outcome, _ = await _run(
        harness, WorkdayAdapter(), "portals/workday/job.html?signin=1", portal=PortalKind.WORKDAY
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED


async def test_workday_signs_in_with_the_vault(harness: Harness) -> None:
    ref = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(ref, SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER, host="127.0.0.1", email="asha.test@example.com", password_ref=ref
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    deps = harness.deps(accounts=StaticAccounts([account]))
    status, outcome, session = await _run(
        harness,
        WorkdayAdapter(),
        "portals/workday/job.html?signin=1",
        portal=PortalKind.WORKDAY,
        deps=deps,
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert all(PASSWORD not in repr(e) for e in session.trace)


async def test_workday_creates_the_account_through_the_overlay(harness: Harness) -> None:
    """Live Workday: the form's Create Account sits under a click overlay, and a header
    "Sign In" also matches by text (seen live: that one was pressed, nothing was sent)."""
    ref = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(ref, SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER, host="127.0.0.1", email="asha.test@example.com", password_ref=ref
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    deps = harness.deps(accounts=StaticAccounts([account]))
    status, outcome, _ = await _run(
        harness,
        WorkdayAdapter(),
        "portals/workday/job.html?signin=1&create=1&overlay=1",
        portal=PortalKind.WORKDAY,
        deps=deps,
    )
    assert status is ApplyStatus.SUBMITTED, outcome


async def _workday_with_account(
    harness: Harness, query: str, answers: dict[str, str] | None = None
) -> tuple[ApplyStatus, Any, Any]:
    ref = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(ref, SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER, host="127.0.0.1", email="asha.test@example.com", password_ref=ref
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    return await _run(
        harness,
        WorkdayAdapter(),
        f"portals/workday/job.html?{query}",
        portal=PortalKind.WORKDAY,
        answers=answers,
        deps=harness.deps(accounts=StaticAccounts([account])),
    )


async def test_workday_signs_in_through_the_email_chooser(harness: Harness) -> None:
    """Seen live: the sign-in step first offered Apple, Google, LinkedIn or email, with
    no password field; nothing was pressed and the job parked as "no Next or Submit
    control". Only "Sign in with email" is pressed."""
    status, outcome, session = await _workday_with_account(harness, "signin=1&chooser=1&overlay=1")
    assert status is ApplyStatus.SUBMITTED, outcome
    assert await session.page.evaluate("window.ssoPressed") == []


async def test_workday_chooser_without_an_account_asks_to_sign_in(harness: Harness) -> None:
    status, outcome, session = await _run(
        harness,
        WorkdayAdapter(),
        "portals/workday/job.html?signin=1&chooser=1",
        portal=PortalKind.WORKDAY,
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED, outcome
    assert await session.page.evaluate("window.ssoPressed") == []


async def test_workday_account_terms_box_is_asked_not_ticked(harness: Harness) -> None:
    """Seen live: Create Account also needs its own terms box. Without the member's
    answer the job asks the question; the box is never ticked on its own."""
    status, outcome, session = await _workday_with_account(
        harness, "signin=1&create=1&terms=1&overlay=1"
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.NEEDS_ANSWER, outcome
    assert "terms and conditions" in outcome.park.detail.lower()
    assert not await session.page.is_checked("#wd-terms")


async def test_workday_account_terms_box_uses_the_members_answer(harness: Harness) -> None:
    label = "I willingly accept the Terms and Conditions for submitting an application with Acme."
    answers = {**ASHA_ANSWERS, question_key(label): "Yes"}
    status, outcome, session = await _workday_with_account(
        harness, "signin=1&create=1&terms=1&overlay=1", answers
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert await session.page.is_checked("#wd-terms")


class _NewAccounts:
    """An account book with no account for this tenant yet: like the live one, a lookup
    never makes one, ``account_for`` makes a new one the site has not confirmed."""

    def __init__(self, harness: Harness) -> None:
        self.secrets = harness.secrets
        self.made: list[PortalAccount] = []

    async def find(self, member_id: str, host: str) -> PortalAccount | None:
        return next((a for a in self.made if (a.member_id, a.host) == (member_id, host)), None)

    async def sign_up_email(self, member_id: str) -> str | None:
        del member_id
        return "asha.test@example.com"

    async def account_for(self, member_id: str, host: str) -> PortalAccount | None:
        found = await self.find(member_id, host)
        if found is not None:
            return found
        ref = SecretRef(member_id=member_id, name=f"portal/{host}/password")
        await self.secrets.put(ref, SecretStr(PASSWORD))
        account = PortalAccount(
            member_id=member_id,
            host=host,
            email="asha.test@example.com",
            password_ref=ref,
            created_by_engine=True,
            confirmed=False,
        )
        self.made.append(account)
        return account


async def test_workday_new_account_is_created_not_signed_in(harness: Harness) -> None:
    """Seen live (Qualys, Thomson Reuters): the step opened on Sign In (overlay named
    "Submit", which the gate never presses) for an account the tenant never had; a new
    password went into the sign-in form and the job parked as "no message". The form's
    own "Create Account" is used instead."""
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    accounts = _NewAccounts(harness)
    status, outcome, session = await _run(
        harness,
        WorkdayAdapter(),
        "portals/workday/job.html?signin=1&chooser=1&overlay=1&submitlabel=1&accountlink=1",
        portal=PortalKind.WORKDAY,
        deps=harness.deps(accounts=accounts),
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert [a.host for a in accounts.made] == ["127.0.0.1"]
    assert all(PASSWORD not in repr(e) for e in session.trace)
    assert not any(e.action == "refused" for e in session.trace)


async def test_workday_confirmed_account_signs_in_not_creates(harness: Harness) -> None:
    """A confirmed account signs in even where the form offers "Create Account"."""
    status, outcome, session = await _workday_with_account(
        harness, "signin=1&chooser=1&overlay=1&accountlink=1"
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert not any(e.label == "Create Account" for e in session.trace)
    assert await session.page.locator("#wd-verify").count() == 0


async def test_workday_sign_in_named_submit_signs_in(harness: Harness) -> None:
    """Seen live (Qualys, Thomson Reuters, Stryker): the sign-in overlay is named
    "Submit". It covers Workday's own sign-in button in a panel holding only the email
    and the password, so the gate takes it as the account step (is_account_submit)."""
    status, outcome, session = await _workday_with_account(
        harness, "signin=1&chooser=1&overlay=1&submitlabel=1"
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert not any(e.action == "refused" for e in session.trace)


async def test_workday_submit_overlay_beside_application_fields_is_refused(
    harness: Harness,
) -> None:
    """The same "Submit" overlay with an application field in its panel is never an
    account step: the gate refuses it and the job parks saying so."""
    status, outcome, _ = await _workday_with_account(
        harness, "signin=1&chooser=1&overlay=1&submitlabel=1&extrafield=1"
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED, outcome
    assert "was not pressed" in outcome.park.detail
    assert "Submit" in outcome.park.detail
    assert "127.0.0.1" in outcome.park.action


async def test_workday_opens_the_emailed_verification_link(harness: Harness) -> None:
    """Seen live (Stryker): Create Account went to the sign-in page with "An email has
    been sent to you. Please verify your account." The emailed link is opened (engine
    only) and the account signs in."""
    link = harness.site.url("portals/workday/activate.html?token=t0k3n")
    harness.mail = FakeMail(code=None, link=link)
    status, outcome, session = await _workday_with_account(
        harness, "signin=1&create=1&overlay=1&verify=1"
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert [r.kind for r in harness.mail.requests] == [OtpKind.LINK]
    assert all("t0k3n" not in repr(e) for e in session.trace)


async def test_workday_verification_link_not_found_parks(harness: Harness) -> None:
    harness.mail = FakeMail(code=None, link=None)
    status, outcome, _ = await _workday_with_account(
        harness, "signin=1&create=1&overlay=1&verify=1"
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED, outcome
    assert "verify" in outcome.park.detail
    assert "verification link" in outcome.park.action


async def test_workday_press_without_answer_says_what_happened(harness: Harness) -> None:
    """Seen live (SailPoint, Mobility Global): Create Account was taken, but the page
    neither changed nor said why; the park says exactly that, not "no message"."""
    adapter = WorkdayAdapter()
    adapter.load_wait_s = 2.0
    ref = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(ref, SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER, host="127.0.0.1", email="asha.test@example.com", password_ref=ref
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    status, outcome, _ = await _run(
        harness,
        adapter,
        "portals/workday/job.html?signin=1&create=1&overlay=1&dead=1",
        portal=PortalKind.WORKDAY,
        deps=harness.deps(accounts=StaticAccounts([account])),
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED, outcome
    assert "showed no message" in outcome.park.detail
    assert "create account on 127.0.0.1" in outcome.park.action


class _QuickWorkday(WorkdayAdapter):
    load_wait_s: ClassVar[float] = 3.0


async def _workday_new_account(
    harness: Harness, query: str, *, made_before: bool = False
) -> tuple[ApplyStatus, Any, Any, _NewAccounts]:
    """Run Workday for a tenant with no confirmed account; ``made_before``: an earlier
    run already made one (unconfirmed)."""
    adapter = _QuickWorkday()
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    accounts = _NewAccounts(harness)
    if made_before:
        await accounts.account_for(MEMBER, "127.0.0.1")
    status, outcome, session = await _run(
        harness,
        adapter,
        f"portals/workday/job.html?{query}",
        portal=PortalKind.WORKDAY,
        deps=harness.deps(accounts=accounts),
    )
    return status, outcome, session, accounts


async def test_workday_blank_page_after_create_account_asks_for_the_email_check(
    harness: Harness,
) -> None:
    """Seen live (LSEG, NCR Voyix): Create Account left a blank Workday shell, and the job
    parked "no Next or Submit control" (an engine fault, retried). It now waits for the
    page, then parks for the new account's email check."""
    status, outcome, _, accounts = await _workday_new_account(
        harness, "signin=1&create=1&overlay=1&blank=1"
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED, outcome
    assert "blank" in outcome.park.detail
    assert "verification link" in outcome.park.action
    assert len(accounts.made) == 1


async def test_workday_waits_for_the_step_after_create_account(harness: Harness) -> None:
    status, outcome, _, _ = await _workday_new_account(
        harness, "signin=1&create=1&overlay=1&blank=1&blankbriefly=1"
    )
    assert status is ApplyStatus.SUBMITTED, outcome


async def test_workday_account_made_before_signs_in_not_creates(harness: Harness) -> None:
    """Seen live (LSEG, NCR Voyix): every retry pressed Create Account again for the
    account an earlier run made. It signs in through the form's own "Sign In" link."""
    status, outcome, session, accounts = await _workday_new_account(
        harness, "signin=1&create=1&overlay=1&signinlink=1", made_before=True
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert len(accounts.made) == 1
    assert not any(e.label == "Create Account" for e in session.trace)


async def test_workday_account_made_before_without_sign_in_parks(harness: Harness) -> None:
    status, outcome, session, _ = await _workday_new_account(
        harness, "signin=1&create=1&overlay=1", made_before=True
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED, outcome
    assert "earlier run" in outcome.park.detail
    assert not any(e.label == "Create Account" for e in session.trace)


async def test_workday_taken_down_posting_is_closed(harness: Harness) -> None:
    """Seen live: a taken-down posting shows Workday's "page not found" page; it waited
    out every wait and parked as "no Next or Submit control". It is closed (BF1)."""
    status, outcome, _ = await _run(
        harness, WorkdayAdapter(), "portals/workday/job.html?closed=1", portal=PortalKind.WORKDAY
    )
    assert status is ApplyStatus.FAILED, outcome
    assert outcome.failure is FailureKind.EXPIRED
    assert "doesn't exist" in outcome.reason


async def test_linkedin_easy_apply_end_to_end(harness: Harness) -> None:
    settings = browser_settings(linkedin_hosts=["127.0.0.1"])
    status, outcome, session = await _run(
        harness,
        LinkedInEasyApplyAdapter(),
        "portals/linkedin/job.html",
        portal=PortalKind.LINKEDIN,
        settings=settings,
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert "sent to" in (outcome.confirmation_text or "")
    used = harness.policy.used[(MEMBER, BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)]
    assert used >= 8, "every LinkedIn page action is charged (S1)"
    unchecks = [e for e in session.trace if e.action == "uncheck"]
    assert unchecks, "the Follow box is unticked"


async def test_linkedin_passes_the_safety_reminder_and_ticks_only_the_required_consent(
    harness: Harness,
) -> None:
    """Seen live (2026-12-05): "Easy Apply" opened LinkedIn's "Job search safety
    reminder" and the job was set aside as a broken selector; on another job the required
    "I consent" box was never ticked and the job stuck. Through the real gate, "Continue
    applying" is an ordinary control, the consent box is ticked, the optional marketing
    box is left alone and the application is sent once."""
    settings = browser_settings(linkedin_hosts=["127.0.0.1"])
    status, outcome, session = await _run(
        harness,
        LinkedInEasyApplyAdapter(),
        "portals/linkedin/safety.html",
        portal=PortalKind.LINKEDIN,
        settings=settings,
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert "marketing=false" in await session.page.content()
    clicks = [e.label for e in session.trace if e.action == "click"]
    assert "Continue applying" in clicks
    checks = [e.selector for e in session.trace if e.action == "check"]
    assert checks == ["css=#_r_ha_"]
    assert not [e for e in session.trace if e.action == "refused"]


async def test_linkedin_budget_exhaustion_parks(harness: Harness) -> None:
    harness.limit(BudgetKind.LINKEDIN_ACTIONS_PER_DAY, 3)
    settings = browser_settings(linkedin_hosts=["127.0.0.1"])
    status, outcome, _ = await _run(
        harness,
        LinkedInEasyApplyAdapter(),
        "portals/linkedin/job.html",
        portal=PortalKind.LINKEDIN,
        settings=settings,
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.BUDGET_EXCEEDED


async def test_linkedin_external_apply_parks(harness: Harness) -> None:
    status, outcome, _ = await _run(
        harness,
        LinkedInEasyApplyAdapter(),
        "portals/linkedin/external.html",
        portal=PortalKind.LINKEDIN,
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.UNKNOWN_PORTAL


class _Page(FakeSession):
    """A session sitting on one fixed page."""

    def __init__(self, url: str, html: str) -> None:
        super().__init__(MEMBER, "opp-1")
        self._url = url
        self._html = html

    async def current_url(self) -> str:
        return self._url

    async def html(self) -> str:
        return self._html


_POSTING = "http://acme-careers.localhost:8000/jobs/backend-1"


@pytest.mark.parametrize(
    ("url", "link", "opened"),
    [
        # B1: LinkedIn's off-site Apply lands on the posting; its own link opens the form.
        (_POSTING, "/jobs/backend-1/apply", [f"goto:{_POSTING}/apply"]),
        # Another origin, or any other link, is never followed.
        (_POSTING, "http://localhost:8000/jobs/backend-1/apply", []),
        (_POSTING, "/jobs/backend-1/share", []),
        # Already on a form step: nothing to open.
        (f"{_POSTING}/apply/a1/personal", None, []),
    ],
)
async def test_testbed_opens_the_application_from_the_posting_page(
    sample_posting: JobPosting, url: str, link: str | None, opened: list[str]
) -> None:
    html = "<main><h1>Backend Engineer II</h1>"
    if link is not None:
        html += f'<p><a class="apply-button" href="{link}">Apply for this job</a></p>'
    page = _Page(url, html + "</main>")
    job = ApplyJob(
        member_id=MEMBER,
        opportunity_id="opp-1",
        posting=sample_posting,
        apply_url=url,
        portal=PortalKind.TESTBED,
        allowed_hosts=["acme-careers.localhost"],
        idempotency_key=IdempotencyKey.for_submit(MEMBER, "opp-1"),
        resume=ResumeArtifact(
            path="/r/resume.pdf", sha256="a" * 64, format=OutputFormat.PDF, page_count=1
        ),
    )
    ctx = ApplyContext(
        job=job, session=page, answers=StaticAnswerProvider({}), policy=InMemoryPolicy()
    )
    assert await LocalTestbedAdapter().prepare(ctx) is None
    assert page.actions == opened


async def test_testbed_multistep_with_otp(harness: Harness) -> None:
    status, outcome, session = await _run(
        harness, LocalTestbedAdapter(), "portals/testbed/step1.html", portal=PortalKind.TESTBED
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    assert len(harness.site.state.posts("/tb/submit")) == 1
    verify = harness.site.state.posts("/tb/verify")
    assert len(verify) == 1
    assert OTP_CODE.encode() in verify[0].body
    assert all(OTP_CODE not in repr(e) for e in session.trace)


async def test_testbed_dry_run_is_ready_without_submitting(harness: Harness) -> None:
    status, outcome, _ = await _run(
        harness,
        LocalTestbedAdapter(),
        "portals/testbed/step1.html",
        portal=PortalKind.TESTBED,
        dry_run=True,
    )
    assert status is ApplyStatus.READY, outcome
    assert outcome.evidence
    assert harness.site.state.posts("/tb/submit") == []


async def test_hidden_submit_next_becomes_submitted_unplanned(harness: Harness) -> None:
    status, outcome, _ = await _run(
        harness, LocalTestbedAdapter(), "pages/hidden_submit.html", portal=PortalKind.TESTBED
    )
    assert status is ApplyStatus.SUBMITTED_UNPLANNED, outcome
    assert len(harness.site.state.posts("/submit")) == 1


async def test_a_short_link_to_the_employers_site_moves_the_job(harness: Harness) -> None:
    """Seen live (Rubrik): a lnkd.in apply link opens LinkedIn's "not on LinkedIn" page;
    the run pressed its link, the gate refused it and the job parked low_confidence.
    The target is the employer's own site, so the job moves there (B1)."""
    session = await harness.open(
        "portals/linkedin/short_link.html", portal=PortalKind.UNKNOWN, company="Globex"
    )
    ctx = ApplyContext(
        job=session.job, session=session, answers=StaticAnswerProvider({}), policy=harness.policy
    )
    with pytest.raises(AppliesOffsite) as moved:
        await run_apply(ShortLinkAdapter(), ctx)
    assert moved.value.url == "https://www.globex.com/company/careers/job.1001?gh_jid=1001"
    assert not any(e.action == "click" for e in session.trace)


async def test_a_short_link_to_a_third_party_site_parks_naming_it(harness: Harness) -> None:
    """Seen live (a Barclays job): the lnkd.in link leads to a blog post on another site.
    It is not the employer's: the job parks site_not_allowed (never an engine fault)."""
    status, outcome, session = await _run(
        harness,
        ShortLinkAdapter(),
        "portals/linkedin/short_link.html?third=1",
        portal=PortalKind.UNKNOWN,
        company="Globex",
    )
    assert status is ApplyStatus.PARKED
    assert outcome.park.reason is ParkReason.SITE_NOT_ALLOWED, outcome
    assert outcome.park.host == "jobsnews247.example"
    assert "third-party" in outcome.park.detail
    assert not any(e.action == "click" for e in session.trace)


async def test_a_short_link_to_a_site_the_member_allowed_moves_the_job(harness: Harness) -> None:
    session = await harness.open(
        "portals/linkedin/short_link.html?third=1",
        portal=PortalKind.UNKNOWN,
        company="Globex",
        approved_hosts=["jobsnews247.example"],
    )
    ctx = ApplyContext(
        job=session.job, session=session, answers=StaticAnswerProvider({}), policy=harness.policy
    )
    with pytest.raises(AppliesOffsite):
        await run_apply(ShortLinkAdapter(), ctx)


async def test_select_adapter_picks_by_url() -> None:
    from snoozehire.adapters import select_adapter

    cases = {
        "https://boards.greenhouse.io/acme/jobs/123": "greenhouse",
        "https://careers.acme.test/jobs?gh_jid=4242": "greenhouse",
        "https://jobs.lever.co/acme/0a1b2c": "lever",
        "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Pune/Backend_R1": "workday",
        "https://jobs.ashbyhq.com/acme/1234": "ashby",
        "https://www.linkedin.com/jobs/view/0000000001/": "linkedin_easy_apply",
        "https://acme-careers.test/jobs/backend-1": "testbed",
        "https://www.naukri.com/job-listings-backend-engineer-globex-pune-1-to-3-years-123456789": (
            "naukri"
        ),
        "https://lnkd.in/g0AbCdEf": "short_link",
    }
    for url, name in cases.items():
        adapter = select_adapter(url)
        assert adapter is not None, url
        assert adapter.name == name, url
    assert select_adapter("https://unknown-portal.example/jobs/1") is None
    # Naukri's search and other pages are not job pages: no adapter claims them.
    assert select_adapter("https://www.naukri.com/python-jobs-in-pune") is None
    html = (Path(__file__).parents[1] / "fixtures/browser/portals/testbed/step1.html").read_text()
    local = select_adapter("http://127.0.0.1:8000/jobs/1", html)
    assert local is not None
    assert local.name == "testbed"


def test_adapters_declare_the_contract() -> None:
    from snoozehire.adapters import default_adapters
    from snoozehire.contracts.adapters import CONTRACT_VERSION

    adapters = default_adapters()
    assert {a.name for a in adapters} == {
        "testbed",
        "linkedin_easy_apply",
        "greenhouse",
        "lever",
        "workday",
        "ashby",
        "naukri",
        "short_link",
    }
    for adapter in adapters:
        assert isinstance(adapter, ApplyAdapter)
        assert isinstance(adapter, BaseFormAdapter)
        assert adapter.contract_version == CONTRACT_VERSION


async def test_a_linkedin_job_applied_outside_snoozehire_says_so(harness: Harness) -> None:
    """Seen live: LinkedIn showed "Application submitted" on jobs the member had applied
    to before SnoozeHire found them; they waited in Needs attention as "other". The
    adapter says so (the executor closes the job: tests/spine/test_apply_executors.py)
    and nothing on the page is touched."""
    with pytest.raises(AlreadyApplied, match="already applied"):
        await _run(
            harness,
            LinkedInEasyApplyAdapter(),
            "portals/linkedin/applied.html",
            portal=PortalKind.LINKEDIN,
        )


async def test_greenhouse_enters_the_emailed_security_code_and_submits_once(
    harness: Harness,
) -> None:
    """Seen live: the first Submit on a Greenhouse board only mailed the member an
    8-character security code (one box per character); the job was left "unknown". The
    press is held, the code is read from the mailbox and entered, Submit is pressed again
    and the application is recorded once."""
    harness.mail.code = "AB12CD34"
    status, outcome, session = await _run(
        harness,
        GreenhouseAdapter(),
        "portals/greenhouse/security_code.html",
        portal=PortalKind.GREENHOUSE,
    )
    assert status is ApplyStatus.SUBMITTED, outcome
    posts = harness.site.state.posts("/portals/greenhouse/applications")
    assert len(posts) == 1
    assert "AB12CD34" in posts[0].body.decode("latin-1")
    assert len(harness.mail.requests) == 1
    assert session.submit_status is ApplyStatus.SUBMITTED
    assert all("AB12CD34" not in repr(e) for e in session.trace)


async def test_greenhouse_without_the_code_in_the_mail_stays_unknown(harness: Harness) -> None:
    """No code in the mailbox: Submit is not pressed again and nothing is sent; the
    first press is recorded as unknown (a re-check), never as submitted (BF2)."""
    harness.mail.code = None
    status, outcome, _ = await _run(
        harness,
        GreenhouseAdapter(),
        "portals/greenhouse/security_code.html",
        portal=PortalKind.GREENHOUSE,
    )
    assert status is ApplyStatus.UNKNOWN, outcome
    assert harness.site.state.posts("/portals/greenhouse/applications") == []
