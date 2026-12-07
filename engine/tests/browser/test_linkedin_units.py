"""LinkedIn Easy Apply without a browser: the late-2026 page shapes seen live on
2026-12-05 (A5, A7, BF11). Fixtures are scrubbed copies of the live pages."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import ClassVar

import pytest

from snoozehire.adapters.base import FillProgress, fill_fields
from snoozehire.adapters.fields import question_key
from snoozehire.adapters.forms import FieldKind, FormField
from snoozehire.adapters.linkedin_easy_apply import LinkedInEasyApplyAdapter
from snoozehire.browser.classify import ElementFacts, classify_control
from snoozehire.contracts.adapters import ApplyContext, ApplyJob
from snoozehire.contracts.jobs import ParkReason, PortalKind
from snoozehire.contracts.tools import ActInput, ActOutput
from tests.browser.helpers import make_job
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import FakeSession

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "browser" / "portals" / "linkedin"
URL = "https://www.linkedin.com/jobs/view/0000000001/"

REMINDER = (FIXTURES / "sdui_safety_reminder.html").read_text(encoding="utf-8")
CONSENT_STEP = (FIXTURES / "sdui_consent_step.html").read_text(encoding="utf-8")
JOB_PAGE = (
    '<main><button aria-label="Easy Apply to this job"><span>Easy Apply</span></button></main>'
)
REVIEW_STEP = """<dialog open><h2>Review your application</h2>
<button aria-label="Submit application">Submit application</button></dialog>"""
CONTINUE = 'act:click:role=link[name="Continue applying"]'
EASY_APPLY = 'act:click:role=button[name="Easy Apply to this job"]'


class Pages(FakeSession):
    """Shows ``pages`` in turn: each successful click that changed the page moves on."""

    def __init__(self, pages: Iterable[str], *, acts: Iterable[ActOutput] = ()) -> None:
        super().__init__("asha", "opp-1", acts=acts)
        self._pages = list(pages)
        self._at = 0

    async def html(self) -> str:
        return self._pages[min(self._at, len(self._pages) - 1)]

    async def act(self, request: ActInput) -> ActOutput:
        output = await super().act(request)
        if request.action.value == "click" and output.ok and output.page_changed:
            self._at += 1
        return output


class Adapter(LinkedInEasyApplyAdapter):
    load_wait_s: ClassVar[float] = 0.0


@pytest.fixture
def job(tmp_path: Path) -> ApplyJob:
    return make_job(URL, tmp_path, allowed_hosts=["www.linkedin.com"], portal=PortalKind.LINKEDIN)


def _ctx(
    job: ApplyJob, session: FakeSession, answers: dict[str, str] | None = None
) -> ApplyContext:
    return ApplyContext(
        job=job,
        session=session,
        answers=StaticAnswerProvider(answers or {}),
        policy=InMemoryPolicy(),
    )


# --------------------------------------------------------------------------- safety reminder


async def test_the_safety_reminder_after_easy_apply_is_passed_with_continue_applying(
    job: ApplyJob,
) -> None:
    """Seen live: "Easy Apply" opened LinkedIn's "Job search safety reminder" ("Review job
    post" / "Continue applying"); it was taken for the application, which had no fields
    and no Next, and the job was set aside as a broken selector."""
    session = Pages([JOB_PAGE, REMINDER, CONSENT_STEP])
    assert await Adapter().prepare(_ctx(job, session)) is None
    assert session.actions == [EASY_APPLY, CONTINUE]


async def test_a_safety_reminder_already_open_is_passed_first(job: ApplyJob) -> None:
    session = Pages([REMINDER, CONSENT_STEP])
    assert await Adapter().prepare(_ctx(job, session)) is None
    assert session.actions == [CONTINUE]


async def test_a_reminder_that_does_not_close_parks_with_the_reason(job: ApplyJob) -> None:
    failed = ActOutput(ok=False, page_changed=False, detail="element not found")
    session = Pages([REMINDER], acts=[failed])
    park = await Adapter().prepare(_ctx(job, session))
    assert park is not None
    assert park.reason is ParkReason.SELECTOR_BROKEN
    assert "safety reminder" in park.detail


@pytest.mark.parametrize("name", ["Continue applying", "Review job post"])
def test_the_reminder_controls_are_not_submit_like(name: str) -> None:
    facts = ElementFacts(tag="a", href=URL, raw_href=URL, in_dialog=True, name=name)
    assert not classify_control(facts, review_step=False).submit_like


# --------------------------------------------------------------------------- consent box


async def test_the_live_consent_box_is_read_as_a_required_consent(job: ApplyJob) -> None:
    """Seen live (2026-12-05): the box's own <label> is empty, "I consent" sits beside
    it and the starred statement above it; it was read with no label and as optional."""
    fields = await Adapter().fields(_ctx(job, Pages([CONSENT_STEP])), CONSENT_STEP)
    box = next(f for f in fields if f.kind is FieldKind.CHECKBOX)
    assert box.label == "I consent"
    assert box.required


async def test_a_required_consent_box_is_ticked_and_the_step_advances(job: ApplyJob) -> None:
    """Seen live: the required "I consent" box was never ticked; Review was pressed twice
    and the job was set aside as stuck with an empty reason."""
    session = Pages([CONSENT_STEP, REVIEW_STEP])
    report = await Adapter().fill(_ctx(job, session))
    assert report.ready_to_submit, report
    assert 'act:check:css=[id="_r_ha_"]' in session.actions


def _box(label: str, *, required: bool) -> FormField:
    return FormField(kind=FieldKind.CHECKBOX, label=label, selector="css=#box", required=required)


@pytest.mark.parametrize(
    ("label", "required"),
    [
        ("I consent", False),  # not required: left alone
        ("I agree to receive marketing emails", True),
        ("I agree to the privacy policy and to newsletter updates", True),
        ("I consent to be contacted about future job opportunities (Privacy Policy)", True),
        ("Follow Acme Careers Testbed to stay up to date with their page", True),
        ("Save this response for future applications", True),
        ("I have a valid driving licence", True),  # not a consent at all
        ("I certify that the information given is true", True),  # opted into, or asked
        # Terms with more than a notice in them stay the member's to decide.
        ("I accept the Terms & Conditions and certify my answers are true", True),
        ("I agree to the Terms of Service, including binding arbitration", True),
        ("I accept the Terms and Conditions and consent to a background check", True),
        ("I accept the Terms & Conditions and agree to receive marketing emails", True),
        ("I accept the Terms & Conditions", False),  # not required: left alone
    ],
)
async def test_only_a_required_plain_consent_is_ticked_without_an_answer(
    job: ApplyJob, label: str, *, required: bool
) -> None:
    session = Pages(["<form></form>"])
    progress = FillProgress()
    await fill_fields(_ctx(job, session), [_box(label, required=required)], progress)
    assert not [a for a in session.actions if a.startswith("act:check")]
    assert len(progress.unanswered) == int(required)


@pytest.mark.parametrize(
    "label",
    [
        "I consent",
        "I agree to the Privacy Policy",
        "I acknowledge the data processing notice",
        # The member's standing decision (2026-12-04): terms and privacy boxes are ticked.
        "I accept the Terms and Conditions",
        "I accept the Terms & Conditions and Privacy Policy",
        "I have read and agree to the Terms of Service",
        "I am 16 or older and have read the Privacy Notice",
        "I've read the Privacy Statement",
        "Terms & Conditions",
        "I willingly accept the Terms and Conditions for submitting an application with Acme.",
    ],
)
async def test_a_required_plain_consent_is_ticked(job: ApplyJob, label: str) -> None:
    session = Pages(["<form></form>"])
    progress = FillProgress()
    await fill_fields(_ctx(job, session), [_box(label, required=True)], progress)
    assert session.actions == ["act:check:css=#box"]
    assert progress.filled == 1
    assert not progress.unanswered


async def test_the_members_own_answer_to_a_consent_box_wins(job: ApplyJob) -> None:
    session = Pages(["<form></form>"])
    progress = FillProgress()
    answers = {question_key("I consent"): "No"}
    await fill_fields(_ctx(job, session, answers), [_box("I consent", required=True)], progress)
    assert session.actions == ["act:uncheck:css=#box"]


# --------------------------------------------------------------------------- other questions

# Scrubbed from live steps (2026-12-05): a Yes / No question whose radios point at the
# question with aria-labelledby (their own <label>s empty, "Yes" / "No" beside them), and
# a two-line question whose radios carry it as aria-label.
LABELLED_BY_RADIOS = """<body><dialog open><div componentkey="easyApplyFieldFocus_ea_validation_p4_0_1">
<p>I am allowing Acme Careers Testbed to contact me about future job opportunities for up
to 1 year.<span> </span><a href="https://www.example.com/privacy">Privacy Policy</a><span> </span>*</p>
<fieldset aria-describedby="error-message-_r_95_" role="radiogroup"><div>
<div><div id="q1">I am allowing Acme Careers Testbed to contact me about future job opportunities
for up to 1 year. <a href="https://www.example.com/privacy">Privacy Policy</a></div>
<div><div><input id="_r_97_" aria-labelledby="q1" type="radio" name="radio-group-_r_95_">
<label for="_r_97_"></label></div><div><p>Yes</p></div></div></div>
<div><div id="q2">I am allowing Acme Careers Testbed to contact me about future job opportunities
for up to 1 year. <a href="https://www.example.com/privacy">Privacy Policy</a></div>
<div><div><input id="_r_99_" aria-labelledby="q2" type="radio" name="radio-group-_r_95_">
<label for="_r_99_"></label></div><div><p>No</p></div></div></div>
</div></fieldset><p>This field is required</p></div>
<button type="button">Next</button></dialog></body>"""

TWO_LINE_QUESTION = """<body><dialog open><div componentkey="easyApplyFieldFocus_ea_validation_p2_0_1">
<p>CTC range- 8-10LPA 3- 5yrs
10-16LPA- 5-8yrs*</p><fieldset role="radiogroup">
<div><div><input id="_r_9a_" aria-label="CTC range- 8-10LPA 3- 5yrs
10-16LPA- 5-8yrs" type="radio" name="radio-group-_r_8t_"><label for="_r_9a_"></label></div>
<div><p>Yes</p></div></div>
<div><div><input id="_r_91_" aria-label="CTC range- 8-10LPA 3- 5yrs
10-16LPA- 5-8yrs" type="radio" name="radio-group-_r_8t_"><label for="_r_91_"></label></div>
<div><p>No</p></div></div></fieldset></div>
<button type="button">Review</button></dialog></body>"""


async def test_radios_labelled_by_the_question_ask_it_with_yes_and_no(job: ApplyJob) -> None:
    """Seen live: the question was read as its group's name ("radio-group-_r_95_") with
    the question as both options, and as optional: it was skipped and the step stuck."""
    (radio,) = await Adapter().fields(_ctx(job, Pages([LABELLED_BY_RADIOS])), LABELLED_BY_RADIOS)
    assert radio.label.startswith("I am allowing Acme Careers Testbed to contact me")
    assert radio.label.endswith("Privacy Policy")
    assert radio.required
    assert [c.label for c in radio.options] == ["Yes", "No"]


async def test_a_two_line_starred_question_is_required(job: ApplyJob) -> None:
    """Seen live: a required question written on two lines was read as optional, left
    unanswered and the step stuck with no reason given."""
    (radio,) = await Adapter().fields(_ctx(job, Pages([TWO_LINE_QUESTION])), TWO_LINE_QUESTION)
    assert radio.required
    assert [c.label for c in radio.options] == ["Yes", "No"]


async def test_an_unanswered_required_question_asks_the_member(job: ApplyJob) -> None:
    report = await Adapter().fill(_ctx(job, Pages([TWO_LINE_QUESTION])))
    assert report.park is not None
    assert report.park.reason is ParkReason.NEEDS_ANSWER
    assert "CTC range" in report.park.detail


# --------------------------------------------------------------------------- stuck steps


async def test_a_stuck_step_says_which_field_the_page_flags(job: ApplyJob) -> None:
    """Seen live: "the step did not advance: " with nothing after it. The park now names
    the field and the page's own message."""
    stuck = ActOutput(ok=True, page_changed=False)
    session = Pages([CONSENT_STEP], acts=[ActOutput(ok=True), stuck])
    answers = {question_key("I consent"): "No"}
    report = await Adapter().fill(_ctx(job, session, answers))
    assert report.park is not None
    assert report.park.reason is ParkReason.STUCK
    assert report.park.detail == "the step did not advance: I consent: This field is required"


async def test_a_stuck_step_keeps_the_sessions_blockers(job: ApplyJob) -> None:
    stuck = ActOutput(ok=True, page_changed=False, blockers=["Email address: missing or invalid"])
    session = Pages([REVIEW_STEP.replace("Submit application", "Next")], acts=[stuck])
    report = await Adapter().fill(_ctx(job, session))
    assert report.park is not None
    assert "Email address: missing or invalid" in report.park.detail


async def test_a_closed_posting_is_not_called_an_external_site(job: ApplyJob) -> None:
    """Seen live: a job showing "No longer accepting applications" (no Apply button) was
    parked as "the job applies on an external site"."""
    closed = "<main><h1>Backend Engineer II</h1><p>No longer accepting applications</p></main>"
    park = await Adapter().prepare(_ctx(job, Pages([closed])))
    assert park is not None
    assert park.reason is ParkReason.OTHER
    assert "no longer accepting applications" in park.detail


async def test_a_note_naming_no_one_field_is_not_a_reason(job: ApplyJob) -> None:
    page = """<body><dialog open><p>Fields marked * are required</p>
<div><label for="a">City *</label><input id="a" value="Pune"></div>
<div><label for="b">Notice period *</label><input id="b" value="0"></div>
<button type="button">Next</button></dialog></body>"""
    stuck = ActOutput(ok=True, page_changed=False)
    answers = {question_key("City"): "Pune", question_key("Notice period"): "0"}
    report = await Adapter().fill(
        _ctx(job, Pages([page], acts=[ActOutput(ok=True), ActOutput(ok=True), stuck]), answers)
    )
    assert report.park is not None
    assert report.park.detail == "the step did not advance: "
