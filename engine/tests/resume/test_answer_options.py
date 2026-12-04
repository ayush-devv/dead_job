"""A saved answer against a form's own options (ADR-0012): fitted by its words, else by
one cheap model step that is kept for reuse; never for a sensitive question, never an
option that is not offered. Industry and function questions per past job. Every model
call is a FakeDriver: no network; every name and answer is made up."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from snoozehire.contracts.driver import FakeDriver, StepResult, StepSpec, StepStatus
from snoozehire.contracts.resume import (
    AnswerSource,
    ContactInfo,
    FactBank,
    FactKind,
    FieldType,
    Profile,
    QaEntry,
    QaOrigin,
    ScreeningQuestion,
)
from snoozehire.contracts.tools import JobTokenClaims, LookupAnswerInput, ToolContext, ToolName
from snoozehire.profile import LookupAnswerHandler, ProfileAnswerProvider, QaBank
from snoozehire.profile.answers import closest_option, is_sensitive, option_map_key
from snoozehire.profile.qa_bank import FileQaBankStore
from snoozehire.profile.slots import OPTION_STEP, SLOT_STEP, SlotResolver, role_asked

from .conftest import fact

MEMBER = "asha"
HEARD = ScreeningQuestion(
    text="How Did You Hear About Us?",
    field_type=FieldType.SELECT,
    options=[
        "Please Select",
        "Career Fair & University Hiring",
        "Job Board",
        "Other",
        "Our Web Site",
        "Referral",
        "Social Network",
    ],
)
FUNCTION = ScreeningQuestion(
    text="Current Job Function",
    field_type=FieldType.SELECT,
    options=[
        "Backend Development",
        "Frontend Development",
        "Full Stack Development",
        "Engineering Management",
        "QA / SDET / Test Engineering",
        "Product Management",
    ],
)
INDUSTRIES = [
    "Select an option",
    "Consulting",
    "Financial Services",
    "Healthcare",
    "Technology",
    "Telecommunications",
]


def _profile() -> Profile:
    return Profile.model_validate(
        {
            "member_id": MEMBER,
            "version": 1,
            "contact": ContactInfo(
                full_name="Asha Test", email="asha.test@example.com", city="Pune", country="IN"
            ),
        }
    )


def _facts(*roles: str) -> FactBank:
    items = [
        fact(f"role-{i}", FactKind.ROLE, text, start=f"20{20 + i}-01", end=end)
        for i, (text, end) in enumerate(
            (r, "present" if n == 0 else "2022-12") for n, r in enumerate(roles)
        )
    ]
    return FactBank(member_id=MEMBER, version=1, items=items)


def _bank() -> QaBank:
    bank = QaBank(MEMBER)
    bank.add("How did you hear about us?", "LinkedIn")
    bank.add("Current Job Function", "Software Engineering")
    bank.add("What is your gender?", "Woman")
    return bank


def _provider(bank: QaBank | None = None, facts: FactBank | None = None) -> ProfileAnswerProvider:
    return ProfileAnswerProvider(
        _profile(),
        bank if bank is not None else _bank(),
        fact_bank=facts
        if facts is not None
        else _facts("Software Engineer, Paylane Payments", "Software Engineer, Telco Example"),
        reference_date=date(2026, 12, 1),
    )


class _Saved:
    def __init__(self) -> None:
        self.entries: list[QaEntry] = []

    async def __call__(self, member_id: str, entry: QaEntry) -> None:
        self.entries.append(entry)


class _Steps:
    """A FakeDriver that also keeps every step it was asked to run."""

    def __init__(self, *outputs: dict[str, object]) -> None:
        self.specs: list[StepSpec] = []
        self._driver = FakeDriver([StepResult.ok(o) for o in outputs])  # type: ignore[arg-type]

    async def run(self, spec: StepSpec) -> StepResult:
        self.specs.append(spec)
        return await self._driver.run(spec)


def _ctx() -> ToolContext:
    now = datetime.now(UTC)
    return ToolContext(
        claims=JobTokenClaims(
            token_id="tok-1",
            member_id=MEMBER,
            opportunity_id="opp-1",
            tools=frozenset({ToolName.LOOKUP_ANSWER}),
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
        )
    )


# --------------------------------------------------------------------------- by words


def test_closest_option_needs_the_whole_answer_or_a_whole_option() -> None:
    assert closest_option("LinkedIn", ["Social Media - LinkedIn", "Naukri"]) == (
        "Social Media - LinkedIn"
    )
    assert closest_option("LinkedIn", ["LinkedIn Job Posting", "Other"]) == "LinkedIn Job Posting"
    assert closest_option("Software Engineering", ["Engineering", "Sales"]) == "Engineering"
    # One shared word is not enough, and two holders are a choice for the member or AI.
    assert closest_option("Software Engineering", ["Engineering Management", "Sales"]) is None
    assert closest_option("LinkedIn", ["LinkedIn Ads", "LinkedIn Post"]) is None
    assert closest_option("LinkedIn", ["Job Board", "Social Network"]) is None
    # Never a negated option, a number or Yes / No.
    assert closest_option("Engineering", ["Non Engineering", "Sales"]) is None
    assert closest_option("Yes", ["Yes, I am", "No"]) is None
    assert closest_option("3", ["3-5 years", "5+ years"]) is None


def test_sensitive_questions() -> None:
    for text in (
        "What is your gender?",
        "Race / Ethnicity",
        "Do you have a disability?",
        "Are you a protected veteran?",
        "Date of Birth",
        "Are you authorised to work in India?",
        "Current CTC",
    ):
        assert is_sensitive(ScreeningQuestion(text=text)), text
    for text in ("How did you hear about us?", "Current Job Function", "Industry"):
        assert not is_sensitive(ScreeningQuestion(text=text)), text


async def test_a_saved_answer_is_fitted_by_its_words_without_a_model() -> None:
    question = HEARD.model_copy(update={"options": ["Social Media - LinkedIn", "Job Board"]})
    answer = await _provider().answer(question)
    assert answer is not None
    assert (answer.value, answer.source) == ("Social Media - LinkedIn", AnswerSource.QA_BANK)


async def test_a_sensitive_answer_is_never_fitted() -> None:
    question = ScreeningQuestion(
        text="What is your gender?",
        field_type=FieldType.SELECT,
        options=["Female", "Male", "Cisgender Woman Identity"],
    )
    provider = _provider()
    assert await provider.answer(question) is None
    assert provider.unfitted(question) is None
    steps = _Steps({"option": "Female"}, {"kind": "preference", "answer": "Female"})
    assert await SlotResolver(steps.run).resolve(provider, question, member_id=MEMBER) is None
    assert all(spec.name != OPTION_STEP for spec in steps.specs)


# --------------------------------------------------------------------------- by the model


async def test_the_model_chooses_the_option_and_it_is_kept_for_reuse() -> None:
    steps = _Steps({"option": "Social Network"})
    saved = _Saved()
    provider = _provider()
    handler = LookupAnswerHandler(
        lambda member_id: _async(provider), resolver=SlotResolver(steps.run, saved)
    )
    out = await handler(_ctx(), LookupAnswerInput(question=HEARD))
    assert out.found
    assert out.answer is not None
    assert (out.answer.value, out.answer.source) == ("Social Network", AnswerSource.AI_CHOSEN)
    (spec,) = steps.specs
    assert spec.name == OPTION_STEP
    assert spec.input["saved_answer"] == "LinkedIn"
    assert "options" in spec.untrusted_keys
    (entry,) = saved.entries
    assert entry.key == option_map_key(HEARD.text, "LinkedIn")
    assert (entry.answer, entry.origin, entry.review) == (
        "Social Network",
        QaOrigin.AI_CHOSEN,
        True,
    )
    # The member's own answer is untouched, and the mapping is no answer slot of its own.
    own = provider.qa_bank.get("how did you hear about us")
    assert own is not None
    assert own.answer == "LinkedIn"
    assert not any("=>" in slot for slot in provider.slot_catalogue())
    assert provider.qa_bank.find("How did you hear about us?") == own
    # Next time: no model call.
    again = await handler(_ctx(), LookupAnswerInput(question=HEARD))
    assert again.answer is not None
    assert again.answer.value == "Social Network"
    assert len(steps.specs) == 1


async def test_a_job_function_in_other_words_is_chosen_from_the_options() -> None:
    steps = _Steps({"option": "Backend Development"})
    answer = await SlotResolver(steps.run).resolve(_provider(), FUNCTION, member_id=MEMBER)
    assert answer is not None
    assert (answer.value, answer.source) == ("Backend Development", AnswerSource.AI_CHOSEN)
    assert steps.specs[0].input["saved_answer"] == "Software Engineering"


async def test_an_option_the_form_does_not_offer_or_a_placeholder_is_refused() -> None:
    for choice in ("Software Engineering", "Please Select", None, "social network"):
        steps = _Steps({"option": choice})
        saved = _Saved()
        answer = await SlotResolver(steps.run, saved).resolve(_provider(), HEARD, member_id=MEMBER)
        assert answer is None, choice
        assert saved.entries == []
    failing = FakeDriver([StepResult.failed(StepStatus.TIMEOUT, "slow")])
    assert await SlotResolver(failing.run).resolve(_provider(), HEARD, member_id=MEMBER) is None


async def test_a_mapped_wording_whose_answer_fits_no_option_is_fitted_by_the_model() -> None:
    steps = _Steps(
        {"kind": "mapped", "slot": "qa:how did you hear about us"}, {"option": "Job Board"}
    )
    question = ScreeningQuestion(
        text="Source of application", field_type=FieldType.RADIO, options=["Job Board", "Referral"]
    )
    answer = await SlotResolver(steps.run).resolve(_provider(), question, member_id=MEMBER)
    assert answer is not None
    assert answer.value == "Job Board"
    assert [s.name for s in steps.specs] == [SLOT_STEP, OPTION_STEP]


# --------------------------------------------------------------------------- per past job


def test_the_role_an_industry_question_is_about() -> None:
    provider = _provider()

    def ask(text: str) -> tuple[str, str] | None:
        return role_asked(provider, ScreeningQuestion(text=text))

    assert ask("Industry (Telco Example)") == ("Software Engineer", "Telco Example")
    assert ask("Position Function at Paylane Payments") == (
        "Software Engineer",
        "Paylane Payments",
    )
    assert ask("Current industry") == ("Software Engineer", "Paylane Payments")
    assert ask("Industry") is None  # two roles: which one?
    assert ask("Preferred industry") is None  # a preference, not a role
    assert ask("How did you hear about us?") is None


async def test_industry_per_past_job_is_chosen_from_that_role_and_kept_per_employer() -> None:
    steps = _Steps({"kind": "preference", "answer": "Telecommunications"})
    saved = _Saved()
    provider = _provider()
    question = ScreeningQuestion(
        text="Industry (Telco Example)", field_type=FieldType.SELECT, options=INDUSTRIES
    )
    answer = await SlotResolver(steps.run, saved).resolve(provider, question, member_id=MEMBER)
    assert answer is not None
    assert (answer.value, answer.source) == ("Telecommunications", AnswerSource.AI_CHOSEN)
    context = steps.specs[0].input["member_context"]
    assert isinstance(context, dict)
    assert context["roles"] == [{"title": "Software Engineer", "employer": "Telco Example"}]
    (entry,) = saved.entries
    assert entry.key == "industry telco example"
    # The other job's industry is a different question.
    other = question.model_copy(update={"text": "Industry (Paylane Payments)"})
    assert await provider.answer(other) is None


async def test_an_industry_question_that_does_not_say_which_job_is_not_answered() -> None:
    steps = _Steps({"kind": "preference", "answer": "Technology"})
    question = ScreeningQuestion(text="Industry", field_type=FieldType.SELECT, options=INDUSTRIES)
    assert await SlotResolver(steps.run).resolve(_provider(), question, member_id=MEMBER) is None
    assert steps.specs == []
    # With one role on file, that role is the one.
    one = _provider(facts=_facts("Software Engineer, Telco Example"))
    steps = _Steps({"kind": "preference", "answer": "Telecommunications"})
    answer = await SlotResolver(steps.run).resolve(one, question, member_id=MEMBER)
    assert answer is not None
    assert answer.value == "Telecommunications"


async def _async(provider: ProfileAnswerProvider) -> ProfileAnswerProvider:
    return provider


def test_an_employer_is_named_without_its_legal_suffix() -> None:
    provider = _provider(
        facts=_facts("Software Engineer, Paylane Payments Pvt Ltd", "Software Engineer, Telco Inc")
    )
    found = role_asked(provider, ScreeningQuestion(text="Industry (Paylane Payments)"))
    assert found == ("Software Engineer", "Paylane Payments Pvt Ltd")
    assert role_asked(provider, ScreeningQuestion(text="Company Industry - Telco")) == (
        "Software Engineer",
        "Telco Inc",
    )


async def test_a_kept_option_survives_the_stored_bank(tmp_path: Path) -> None:
    store = FileQaBankStore(tmp_path)
    bank = _bank()
    store.save(bank)
    steps = _Steps({"option": "Social Network"})

    async def save(member_id: str, entry: QaEntry) -> None:
        stored = store.load(member_id)
        stored.insert(entry)
        store.save(stored)

    await SlotResolver(steps.run, save).resolve(_provider(_bank()), HEARD, member_id=MEMBER)
    reloaded = _provider(store.load(MEMBER))
    answer = await reloaded.answer(HEARD)
    assert answer is not None
    assert (answer.value, answer.source) == ("Social Network", AnswerSource.AI_CHOSEN)
    assert len(steps.specs) == 1
