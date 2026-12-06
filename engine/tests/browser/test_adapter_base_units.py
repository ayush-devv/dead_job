"""Tier-1 adapter base without a browser: the MultiStepAdapter park branches and the X6
scripted adapter a proposal renders (X2, X6, BF6, BF7, BF11, S4, H4).

The scripted adapter is built the way a reviewer would get it: from the source
:func:`~snoozehire.browser.learning.render_adapter_module` writes for a proposal.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import ClassVar

import pytest

from snoozehire.adapters.base import (
    BaseFormAdapter,
    MultiStepAdapter,
    ScriptedAdapter,
    bare_number,
    match_choice,
)
from snoozehire.adapters.forms import Choice
from snoozehire.browser.learning import render_adapter_module
from snoozehire.contracts.adapters import ApplyContext, ApplyJob, ApplyStatus
from snoozehire.contracts.errors import GateRefusalCode
from snoozehire.contracts.jobs import ParkReason, PortalKind
from snoozehire.contracts.resume import Answer, AnswerSource, ScreeningQuestion
from snoozehire.contracts.tools import ActInput, ActOutput
from tests.browser.helpers import make_job
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import FakeSession

HOST = "careers.acme-testbed.example"
URL = f"https://{HOST}/apply"


# --------------------------------------------------------------------------- fakes


class PageFlow(FakeSession):
    """A fake session that shows ``pages`` in turn: a click on a Next control moves to
    the next page; scripted ``act`` answers override the default ``ok``."""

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


class ConfidenceAnswers:
    """Answers every question by key with a fixed confidence (BF11)."""

    def __init__(self, answers: Mapping[str, str], confidence: float) -> None:
        self._answers = dict(answers)
        self._confidence = confidence

    async def answer(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        del country
        value = self._answers.get(question.key or question.text.strip().lower())
        if value is None:
            return None
        return Answer(
            value=value,
            source=AnswerSource.STANDING_ANSWER,
            confidence=self._confidence,
            question_key=question.key,
        )


@pytest.fixture
def job(tmp_path: Path) -> ApplyJob:
    return make_job(URL, tmp_path, allowed_hosts=[HOST], portal=PortalKind.UNKNOWN)


def _ctx(job: ApplyJob, session: FakeSession, answers: object | None = None) -> ApplyContext:
    provider = answers if answers is not None else StaticAnswerProvider({"first_name": "Asha"})
    return ApplyContext(
        job=job,
        session=session,
        answers=provider,  # type: ignore[arg-type]
        policy=InMemoryPolicy(),
    )


# --------------------------------------------------------------------------- multi-step


class TwoStepAdapter(MultiStepAdapter):
    adapter_name: ClassVar[str] = "two-step"
    form_scope: ClassVar[str | None] = "#apply"
    max_steps: ClassVar[int] = 2
    load_wait_s: ClassVar[float] = 0.0


STEP_WITH_NEXT = """<form id="apply">
<label for="fn">First name</label><input id="fn" name="first_name" required>
<button type="button" id="next">Next</button></form>"""
STEP_WITH_SUBMIT = """<form id="apply">
<label for="fn2">First name</label><input id="fn2" name="first_name">
<button type="submit" id="go">Submit application</button></form>"""
STEP_WITHOUT_CONTROLS = """<form id="apply">
<label for="fn">First name</label><input id="fn" name="first_name"></form>"""


async def test_multistep_reaches_the_submit_step(job: ApplyJob) -> None:
    session = PageFlow([STEP_WITH_NEXT, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(_ctx(job, session))
    assert report.ready_to_submit, report
    assert "act:click:css=#next" in session.actions


async def test_multistep_parks_without_a_next_or_submit_control(job: ApplyJob) -> None:
    report = await TwoStepAdapter().fill(_ctx(job, PageFlow([STEP_WITHOUT_CONTROLS])))
    assert not report.ready_to_submit
    assert report.park is not None
    assert report.park.reason is ParkReason.SELECTOR_BROKEN
    assert report.park.detail == "no Next or Submit control"


async def test_multistep_parks_when_the_step_does_not_advance(job: ApplyJob) -> None:
    stuck = ActOutput(ok=True, page_changed=False, detail="validation error shown")
    session = PageFlow([STEP_WITH_NEXT], acts=[ActOutput(ok=True), stuck])
    report = await TwoStepAdapter().fill(_ctx(job, session))
    assert report.park is not None
    assert report.park.reason is ParkReason.STUCK
    assert "did not advance" in report.park.detail
    assert "validation error shown" in report.park.detail


async def test_multistep_parks_after_too_many_steps(job: ApplyJob) -> None:
    session = PageFlow([STEP_WITH_NEXT, STEP_WITH_NEXT, STEP_WITH_NEXT, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(_ctx(job, session))
    assert report.park is not None
    assert report.park.reason is ParkReason.STUCK
    assert report.park.detail == "too many steps"
    assert session.actions.count("act:click:css=#next") == 2


async def test_multistep_a_next_refused_as_submit_like_is_the_submit_step(job: ApplyJob) -> None:
    """A "Next" the gate refuses as submit-like is the real Submit: ready, and the
    adapter's submit goes through ``submit_application`` (ADR-0005)."""
    refused = ActOutput(ok=False, refused=GateRefusalCode.SUBMIT_LIKE_CONTROL)
    session = PageFlow([STEP_WITH_NEXT], acts=[ActOutput(ok=True), refused])
    report = await TwoStepAdapter().fill(_ctx(job, session))
    assert report.ready_to_submit, report


async def test_multistep_dry_run_stops_at_a_closed_gate(job: ApplyJob) -> None:
    closed = ActOutput(ok=False, refused=GateRefusalCode.GATE_CLOSED)
    session = PageFlow([STEP_WITH_NEXT], acts=[ActOutput(ok=True), closed])
    dry = job.model_copy(update={"dry_run": True})
    report = await TwoStepAdapter().fill(_ctx(dry, session))
    assert report.ready_to_submit, report
    assert report.evidence


async def test_multistep_unanswered_required_field_stops(job: ApplyJob) -> None:
    session = PageFlow([STEP_WITH_NEXT, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({})))
    assert not report.ready_to_submit
    assert report.park is not None
    assert report.park.reason is ParkReason.NEEDS_ANSWER
    assert not any(a.startswith("act:click") for a in session.actions)


# --------------------------------------------------------------------------- X6 scripted


def _proposal(steps: list[dict[str, str]]) -> type[ScriptedAdapter]:
    """The adapter class a proposal module defines (as a reviewer would load it)."""
    source = render_adapter_module("acme-testbed", HOST, steps)
    namespace: dict[str, object] = {}
    exec(compile(source, "<proposal>", "exec"), namespace)  # noqa: S102 - our own render
    adapter = namespace["AcmeTestbedAdapter"]
    assert isinstance(adapter, type)
    assert issubclass(adapter, ScriptedAdapter)
    return adapter


BASE_STEPS = [
    {"kind": "goto", "url": URL},
    {"kind": "fill", "selector": "css=#first", "label": "First name"},
]
SUBMIT = {"kind": "submit", "selector": "css=#send", "label": "Submit application"}


async def test_scripted_proposal_replays_up_to_submit(job: ApplyJob) -> None:
    steps = [
        *BASE_STEPS,
        {"kind": "select", "selector": "css=#sponsor", "label": "Do you need visa sponsorship?"},
        {"kind": "upload", "selector": "css=#cv", "label": "Resume", "artifact": "resume"},
        {"kind": "check", "selector": "css=#consent", "label": "I agree to be contacted"},
        SUBMIT,
    ]
    adapter = _proposal(steps)()
    session = PageFlow(["<form></form>"])
    answers = StaticAnswerProvider({"first_name": "Asha", "sponsorship": "No"})
    report = await adapter.fill(_ctx(job, session, answers))
    assert report.ready_to_submit, report
    assert report.fields_filled == 4
    assert session.actions == [
        f"goto:{URL}",
        "act:type:css=#first",
        "act:select:css=#sponsor",
        "act:upload:css=#cv",
        "act:check:css=#consent",
    ]
    assert await adapter.submit_target(_ctx(job, session)) == "css=#send"
    assert adapter.detect(URL) == pytest.approx(0.9)


@pytest.mark.parametrize(
    ("step", "reason"),
    [
        (
            {"kind": "fill", "selector": "css=#ssn", "label": "Social Security Number"},
            ParkReason.SENSITIVE_FIELD,
        ),
        (
            {"kind": "fill", "selector": "css=#card", "label": "Credit card number"},
            ParkReason.SCAM_SUSPECTED,
        ),
        (
            {
                "kind": "upload",
                "selector": "css=#id",
                "label": "Passport copy",
                "artifact": "resume",
            },
            ParkReason.ID_UPLOAD_APPROVAL,
        ),
        (
            {"kind": "click", "selector": "css=#pay", "label": "Pay the application fee"},
            ParkReason.SCAM_SUSPECTED,
        ),
    ],
)
async def test_scripted_proposal_hard_stops_like_a_parsed_form(
    job: ApplyJob, step: dict[str, str], reason: ParkReason
) -> None:
    """BF7/S4: a recorded step on a sensitive, payment or ID-upload field parks before
    anything is typed, uploaded or clicked there."""
    adapter = _proposal([*BASE_STEPS, step, SUBMIT])()
    session = PageFlow(["<form></form>"])
    answers = StaticAnswerProvider({"first_name": "Asha", "ssn": "000-00-0000"})
    report = await adapter.fill(_ctx(job, session, answers))
    assert not report.ready_to_submit
    assert report.park is not None
    assert report.park.reason is reason
    assert not any(a.endswith(step["selector"]) for a in session.actions)
    assert "act:type:css=#first" in session.actions


async def test_scripted_proposal_parks_a_low_confidence_answer(job: ApplyJob) -> None:
    adapter = _proposal([*BASE_STEPS, SUBMIT])()
    session = PageFlow(["<form></form>"])
    answers = ConfidenceAnswers({"first_name": "Asha"}, confidence=0.4)
    report = await adapter.fill(_ctx(job, session, answers))
    assert report.park is not None
    assert report.park.reason is ParkReason.LOW_CONFIDENCE
    assert "First name" in report.park.detail
    assert not any(a.startswith("act:type") for a in session.actions)
    # At the threshold the answer is used.
    sure = ConfidenceAnswers({"first_name": "Asha"}, confidence=adapter.min_confidence)
    report = await adapter.fill(_ctx(job, PageFlow(["<form></form>"]), sure))
    assert report.ready_to_submit


async def test_scripted_proposal_parks_an_unknown_answer_as_needs_answer(job: ApplyJob) -> None:
    adapter = _proposal([*BASE_STEPS, SUBMIT])()
    report = await adapter.fill(_ctx(job, PageFlow(["<form></form>"]), StaticAnswerProvider({})))
    assert report.park is not None
    assert report.park.reason is ParkReason.NEEDS_ANSWER
    assert [q.key for q in report.unanswered] == ["first_name"]


async def test_scripted_proposal_without_a_cover_letter_asks_for_one(job: ApplyJob) -> None:
    """A recorded cover-letter upload on a job with no cover letter is a question for
    the member, not a broken selector (and nothing is uploaded)."""
    upload = {
        "kind": "upload",
        "selector": "css=#cl",
        "label": "Cover letter",
        "artifact": "cover_letter",
    }
    adapter = _proposal([*BASE_STEPS, upload, SUBMIT])()
    session = PageFlow(["<form></form>"])
    assert job.cover_letter is None
    report = await adapter.fill(_ctx(job, session))
    assert report.park is not None
    assert report.park.reason is ParkReason.NEEDS_ANSWER
    assert report.park.reason is not ParkReason.SELECTOR_BROKEN
    assert "act:upload:css=#cl" not in session.actions
    # With a cover letter for the job, the recorded upload runs.
    with_letter = job.model_copy(update={"cover_letter": job.resume})
    session = PageFlow(["<form></form>"])
    report = await adapter.fill(_ctx(with_letter, session))
    assert report.ready_to_submit, report
    assert "act:upload:css=#cl" in session.actions


async def test_scripted_proposal_parks_a_refused_step_as_selector_broken(job: ApplyJob) -> None:
    adapter = _proposal([*BASE_STEPS, SUBMIT])()
    refused = ActOutput(ok=False, detail="no such element")
    report = await adapter.fill(_ctx(job, PageFlow(["<form></form>"], acts=[refused])))
    assert report.park is not None
    assert report.park.reason is ParkReason.SELECTOR_BROKEN
    assert report.park.detail == "no such element"


async def test_scripted_adapter_verify_needs_the_gate(job: ApplyJob) -> None:
    """The scripted adapter inherits the BF2-safe verify: a plain session that does not
    observe the gate never makes a thanks page count while a Submit is shown."""
    adapter = _proposal([*BASE_STEPS, SUBMIT])()
    page = "<form><button>Submit application</button></form><p>Thanks for applying!</p>"
    verified = await adapter.verify(_ctx(job, PageFlow([page])))
    assert verified.status is ApplyStatus.UNKNOWN


STEP_NUMBER_REJECTED = """<form id="apply">
<label for="np">Notice period</label><input id="np" name="notice" value="0 days">
<p>Invalid input</p>
<button type="button" id="next">Next</button></form>"""


async def test_a_number_typed_with_its_unit_is_retyped_bare_once(job: ApplyJob) -> None:
    """Seen live (LinkedIn): "0 days" for the notice period was "Invalid input" and the
    job was set aside as stuck. The number alone is typed and Next pressed once more."""
    stuck = ActOutput(ok=True, page_changed=False, detail="validation error shown")
    session = PageFlow([STEP_NUMBER_REJECTED, STEP_WITH_SUBMIT], acts=[stuck])
    report = await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({})))
    assert report.ready_to_submit, report
    assert "act:type:css=#np" in session.actions
    assert session.actions.count("act:click:css=#next") == 2


async def test_without_a_number_error_a_stuck_step_is_not_retyped(job: ApplyJob) -> None:
    unitless = STEP_NUMBER_REJECTED.replace("<p>Invalid input</p>", "<p>Please review</p>")
    stuck = ActOutput(ok=True, page_changed=False, detail="validation error shown")
    session = PageFlow([unitless], acts=[stuck])
    report = await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({})))
    assert report.park is not None
    assert report.park.reason is ParkReason.STUCK
    assert not any(a.startswith("act:type") for a in session.actions)


STEP_WITH_TYPEAHEAD = """<form id="apply">
<label for="loc">City</label>
<input id="loc" name="city" required aria-autocomplete="list" aria-owns="loc-results">
<div id="loc-results" role="listbox">
  <div role="option" id="o1">Mumbai, Maharashtra, India</div>
  <div role="option" id="o2">Pune, Maharashtra, India</div>
  <div role="option" id="o3">Pune Cantonment, Maharashtra, India</div>
</div>
<button type="button" id="next">Next</button></form>"""


async def test_a_type_ahead_field_picks_the_matching_suggestion(job: ApplyJob) -> None:
    """Seen live (LinkedIn): the location field kept the city typed but never picked from
    its list, so the step never advanced and the job was set aside as stuck."""
    session = PageFlow([STEP_WITH_TYPEAHEAD, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({"city": "Pune"})))
    assert report.ready_to_submit, report
    typed = session.actions.index("act:type:css=#loc")
    assert session.actions[typed + 1] == "act:click:css=#o2"  # the first that starts with it


async def test_a_type_ahead_without_a_matching_suggestion_stays_as_typed(job: ApplyJob) -> None:
    session = PageFlow([STEP_WITH_TYPEAHEAD, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(
        _ctx(job, session, StaticAnswerProvider({"city": "Chennai"}))
    )
    assert report.ready_to_submit, report
    assert not any(a.startswith("act:click:css=#o") for a in session.actions)


STEP_WITH_YEARS_LIST = """<form id="apply">
<label for="yrs">Years of experience</label>
<input id="yrs" name="years" required aria-autocomplete="list" aria-owns="yrs-list">
<div id="yrs-list" role="listbox">
  <div role="option" id="y1">12+ years</div>
  <div role="option" id="y2">10-12 years</div>
  <div role="option" id="y3">Less than 2 years</div>
</div>
<button type="button" id="next">Next</button></form>"""


class RangeAnswers:
    """Answers "1" to the bare question and the fitting range when asked with options."""

    async def answer(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        del country
        value = "Less than 2 years" if question.options else "1"
        return Answer(value=value, source=AnswerSource.PROFILE, question_key=question.key)


async def test_a_typed_number_never_picks_a_longer_number_from_the_list(job: ApplyJob) -> None:
    """Seen live (Greenhouse, a dropdown read as a type-ahead): a years answer of "1" was
    typed and "12+ years" picked by its prefix. A number only matches a whole number;
    with no such suggestion the field is asked again with the list as its options."""
    session = PageFlow([STEP_WITH_YEARS_LIST, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(_ctx(job, session, RangeAnswers()))
    assert report.ready_to_submit, report
    assert "act:click:css=#y1" not in session.actions
    assert "act:click:css=#y2" not in session.actions
    typed = session.actions.index("act:type:css=#yrs")
    assert session.actions[typed + 1] == "act:click:css=#y3"


async def test_a_typed_number_with_no_fitting_suggestion_picks_nothing(job: ApplyJob) -> None:
    session = PageFlow([STEP_WITH_YEARS_LIST, STEP_WITH_SUBMIT])
    await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({"years": "1"})))
    assert not any(a.startswith("act:click:css=#y") for a in session.actions)


@pytest.mark.parametrize(
    ("labels", "value", "expected"),
    [
        (["12+ years", "10-12 years"], "1", None),
        (["12+ years", "1-2 years"], "1", "1-2 years"),
        (["3", "30+"], "30", "30+"),
        (["Pune, India", "Mumbai, India"], "Pune", "Pune, India"),
    ],
)
def test_match_choice_never_matches_inside_a_longer_number(
    labels: list[str], value: str, expected: str | None
) -> None:
    chosen = match_choice([Choice(label=t, value=t) for t in labels], value)
    assert (chosen.label if chosen else None) == expected


STEP_DECIMAL_REJECTED = """<form id="apply">
<div><label for="java">Years with Core Java</label><input id="java" name="java" value="1.4">
<p>Invalid input</p></div>
<div><label for="ctc">Current CTC</label><input id="ctc" name="ctc" value="12.75"></div>
<button type="button" id="next">Next</button></form>"""


async def test_a_decimal_the_field_rejected_becomes_its_whole_number(job: ApplyJob) -> None:
    """Seen live (LinkedIn): "1.4" years with Core Java was "Invalid input". Only the field
    showing the error is retyped, as completed years ("1"); the CTC beside it, with no
    error, keeps "12.75"."""
    stuck = ActOutput(ok=True, page_changed=False, detail="validation error shown")
    session = PageFlow([STEP_DECIMAL_REJECTED, STEP_WITH_SUBMIT], acts=[stuck])
    report = await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({})))
    assert report.ready_to_submit, report
    assert "act:type:css=#java" in session.actions
    assert "act:type:css=#ctc" not in session.actions


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0 days", "0"),
        ("12.75 LPA", "12.75"),
        ("1.4", "1"),
        ("2.9", "2"),
        ("3", None),
        ("abc", None),
        ("+1 555 0100 199", "5550100199"),  # "digits only, no country code"
    ],
)
def test_bare_number(value: str, expected: str | None) -> None:
    assert bare_number(value) == expected


STEP_WITH_PREFILLED_TYPEAHEAD = STEP_WITH_TYPEAHEAD.replace(
    'aria-owns="loc-results">', 'aria-owns="loc-results" value="Pune">'
).replace(" required ", " ")


async def test_a_type_ahead_the_site_prefilled_is_picked_from_its_list(job: ApplyJob) -> None:
    """Seen live (LinkedIn): the site put the city from the member's profile into its
    location type-ahead without picking it, so the step would not advance."""
    session = PageFlow([STEP_WITH_PREFILLED_TYPEAHEAD, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({})))
    assert report.ready_to_submit, report
    typed = session.actions.index("act:type:css=#loc")
    assert session.actions[typed + 1] == "act:click:css=#o2"


STEP_CLOSED_TYPEAHEAD = """<form id="apply">
<label for="loc">City</label>
<input id="loc" name="city" required aria-autocomplete="list">
<button type="button" id="next">Next</button></form>"""


class OpensOnTyping(PageFlow):
    """LinkedIn's type-ahead: no list and no aria-owns until something is typed."""

    async def act(self, request: ActInput) -> ActOutput:
        output = await super().act(request)
        if request.action.value == "type" and request.target == "css=#loc":
            self._pages[0] = STEP_WITH_TYPEAHEAD  # the list opens, linked by aria-owns
        return output


async def test_a_type_ahead_whose_list_opens_only_after_typing_is_picked(job: ApplyJob) -> None:
    """Seen live (LinkedIn): aria-owns appears only once the list opens, so the field read
    before typing looked plain and nothing was picked; the list is found through the
    field after typing."""
    session = OpensOnTyping([STEP_CLOSED_TYPEAHEAD, STEP_WITH_SUBMIT])
    report = await TwoStepAdapter().fill(_ctx(job, session, StaticAnswerProvider({"city": "Pune"})))
    assert report.ready_to_submit, report
    typed = session.actions.index("act:type:css=#loc")
    assert session.actions[typed + 1] == "act:click:css=#o2"


STEP_LOADING = """<div id="apply"><div class="spinner" role="progressbar"></div></div>"""


class LoadsSlowly(PageFlow):
    """A window that shows a spinner for its first two looks, then the step."""

    def __init__(self, pages: Iterable[str]) -> None:
        super().__init__(pages)
        self._looks = 0

    async def html(self) -> str:
        self._looks += 1
        return STEP_LOADING if self._looks <= 2 else await super().html()


class PatientTwoStep(TwoStepAdapter):
    load_wait_s: ClassVar[float] = 3.0


async def test_a_step_still_loading_is_waited_for(job: ApplyJob) -> None:
    """Seen live (LinkedIn): the Easy Apply window still showed its spinner, so there was
    no Next or Submit control and the job was parked as broken."""
    session = LoadsSlowly([STEP_WITH_NEXT, STEP_WITH_SUBMIT])
    report = await PatientTwoStep().fill(_ctx(job, session))
    assert report.ready_to_submit, report
    assert "act:click:css=#next" in session.actions


# --------------------------------------------------------------------------- single page


class OnePage(BaseFormAdapter):
    adapter_name: ClassVar[str] = "one-page"
    form_scope: ClassVar[str | None] = "#application-form"


class ReactForm(FakeSession):
    """A one-page form whose markup shows typed values (as React's does). With
    ``hydrates``, the first value typed is lost once the second is typed: the page's
    script took over after it (seen live on Greenhouse)."""

    def __init__(self, *, shows_values: bool = True, hydrates: bool = True) -> None:
        super().__init__("asha", "opp-1")
        self.values = {"first_name": "", "last_name": ""}
        self._shows = shows_values
        self._hydrates = hydrates

    async def html(self) -> str:
        first = self.values["first_name"] if self._shows else ""
        last = self.values["last_name"] if self._shows else ""
        return f"""<form id="application-form">
          <label for="first_name">First Name</label>
          <input id="first_name" type="text" required value="{first}">
          <label for="last_name">Last Name</label>
          <input id="last_name" type="text" required value="{last}">
          <label>Resume/CV</label><button type="button">Attach</button>
          <input id="resume" class="visually-hidden" type="file">
          <label>Cover Letter</label><button type="button">Attach</button>
          <input id="cover_letter" class="visually-hidden" type="file">
          <button type="submit">Submit application</button>
        </form>"""

    async def act(self, request: ActInput) -> ActOutput:
        output = await super().act(request)
        if request.action.value == "type":
            field_id = request.target.removeprefix("css=#")
            self.values[field_id] = request.value or ""
            if field_id == "last_name" and self._hydrates:
                self._hydrates = False
                self.values["first_name"] = ""
        return output


NAMES = StaticAnswerProvider({"first_name": "Asha", "last_name": "Test"})


async def test_a_field_the_page_emptied_after_typing_is_typed_again(job: ApplyJob) -> None:
    """Seen live (Greenhouse): "First Name" was typed as the page loaded and emptied when
    its script took over; Submit was refused with "First Name is required"."""
    session = ReactForm()
    report = await OnePage().fill(_ctx(job, session, NAMES))
    assert report.ready_to_submit, report
    assert session.actions.count("act:type:css=#first_name") == 2
    assert session.actions.count("act:type:css=#last_name") == 1
    assert session.values == {"first_name": "Asha", "last_name": "Test"}


async def test_markup_without_typed_values_types_each_field_once(job: ApplyJob) -> None:
    """A plain page keeps typed values out of its markup: nothing tells a field was
    emptied, so nothing is typed twice."""
    session = ReactForm(shows_values=False, hydrates=False)
    report = await OnePage().fill(_ctx(job, session, NAMES))
    assert report.ready_to_submit, report
    assert session.actions.count("act:type:css=#first_name") == 1


async def test_the_resume_goes_to_the_file_input_named_resume(job: ApplyJob) -> None:
    """Seen live (Greenhouse): the file inputs' labels are their buttons ("Attach"), so
    the resume was never attached. The input's own id says which is which; the cover
    letter input stays empty when the job has no cover letter."""
    session = ReactForm(hydrates=False)
    await OnePage().fill(_ctx(job, session, NAMES))
    assert "act:upload:css=#resume" in session.actions
    assert "act:upload:css=#cover_letter" not in session.actions
