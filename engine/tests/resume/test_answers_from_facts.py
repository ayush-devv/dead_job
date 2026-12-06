"""Answers the member's data already gives, before a job parks as ``needs_answer``:
education (school, graduation year, CGPA), "former employee of <Company>", preferred
location, and the fact step (``answer_fact.v1``) that reads an answer from the fact bank
and is checked in code. Every model call is a FakeDriver: no network. All data is
made up (Example University, Example Corp, Globex)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from snoozehire.app.answers import AnswerProviders
from snoozehire.contracts.driver import FakeDriver, StepResult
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
    WorkAuthorization,
)
from snoozehire.profile import FileQaBankStore, ProfileAnswerProvider, QaBank
from snoozehire.profile.answers import worked_there_answer
from snoozehire.profile.country_packs import FieldKey, match_field
from snoozehire.profile.derived import plain_question
from snoozehire.profile.slots import FACT_STEP, SLOT_STEP, SlotResolver, derivable, is_factual

from .conftest import fact, rich_bank

MEMBER = "asha"
TODAY = date(2026, 12, 1)


def _bank(*extra: object) -> FactBank:
    bank = rich_bank()
    items = [i for i in bank.items if i.kind is not FactKind.EDUCATION]
    items.append(
        fact(
            "edu-1",
            FactKind.EDUCATION,
            "B.Tech in Computer Science, Example University, CGPA 8.4 / 10",
            start="2017-08",
            end="2021-05",
        )
    )
    return bank.model_copy(update={"items": [*items, *extra]})


def _profile(**extra: object) -> Profile:
    base: dict[str, object] = {
        "member_id": MEMBER,
        "version": 1,
        "contact": ContactInfo(
            full_name="Asha Test", email="asha.test@example.com", city="Pune", country="IN"
        ),
        "notice_period_days": 30,
        "willing_to_relocate": True,
        "preferred_cities": ["Gurugram", "Pune"],
    }
    base.update(extra)
    return Profile.model_validate(base)


def _provider(bank: FactBank | None = None, **extra: object) -> ProfileAnswerProvider:
    return ProfileAnswerProvider(
        _profile(**extra),
        QaBank(MEMBER),
        fact_bank=bank if bank is not None else _bank(),
        reference_date=TODAY,
    )


async def _value(question: ScreeningQuestion, **extra: object) -> object:
    answer = await _provider(**extra).answer(question, country="IN")  # type: ignore[arg-type]
    return None if answer is None else answer.value


class _Saved:
    def __init__(self) -> None:
        self.entries: list[QaEntry] = []

    async def __call__(self, member_id: str, entry: QaEntry) -> None:
        assert member_id == MEMBER
        self.entries.append(entry)


def _driver(slot: dict[str, object], facts: dict[str, object] | None = None) -> FakeDriver:
    driver = FakeDriver()
    driver.queue(StepResult.ok(slot), name=SLOT_STEP)  # type: ignore[arg-type]
    if facts is not None:
        driver.queue(StepResult.ok(facts), name=FACT_STEP)  # type: ignore[arg-type]
    return driver


# --------------------------------------------------------------------------- education


def test_a_combobox_placeholder_is_not_part_of_the_question() -> None:
    asked = plain_question(ScreeningQuestion(text="School * Select an option"))
    assert asked.text == "School"
    assert plain_question(ScreeningQuestion(text="Degree Select an option")).text == "Degree"
    # A label that only starts with "Please select" keeps its words.
    keep = "Please select the location(s) to which you are applying *"
    assert plain_question(ScreeningQuestion(text=keep)).text == keep.rstrip(" *")


async def test_school_is_answered_from_the_education_fact() -> None:
    for text in ("School * Select an option", "School (education history)", "College attended"):
        assert await _value(ScreeningQuestion(text=text)) == "Example University"
    dropdown = ScreeningQuestion(
        text="School * Select an option",
        field_type=FieldType.SELECT,
        options=["Other University", "Example University", "(School not listed)"],
    )
    assert await _value(dropdown) == "Example University"


async def test_graduation_year_and_cgpa_are_read_from_the_fact() -> None:
    assert await _value(ScreeningQuestion(text="Year of graduation")) == "2021"
    number = ScreeningQuestion(text="Graduation year", field_type=FieldType.NUMBER)
    assert await _value(number) == 2021.0
    assert await _value(ScreeningQuestion(text="CGPA")) == "8.4/10"
    assert await _value(ScreeningQuestion(text="CGPA (out of 10)")) == "8.4"
    gpa = ScreeningQuestion(text="What is your CGPA?", field_type=FieldType.NUMBER)
    assert await _value(gpa) == 8.4
    # Never converted: another scale or a percentage is asked.
    assert await _value(ScreeningQuestion(text="GPA (out of 4)")) is None
    assert await _value(ScreeningQuestion(text="Percentage of marks in graduation")) is None
    # Nor a school-level grade the fact does not state.
    assert await _value(ScreeningQuestion(text="Class 12th percentage / CGPA")) is None


async def test_no_grade_on_record_is_not_guessed() -> None:
    assert await _value(ScreeningQuestion(text="CGPA"), bank=rich_bank()) is None


# --------------------------------------------------------------------------- former employee


def test_former_employee_of_a_named_company() -> None:
    bank = _bank()
    yes_no = ["Yes", "No"]

    def ask(text: str, roles: FactBank = bank) -> bool | None:
        return worked_there_answer(ScreeningQuestion(text=text, options=yes_no), roles)

    assert (
        ask("Are you a former employee of Globex Health, Globex Inc. or any Globex affiliate?")
        is False
    )
    assert (
        ask(
            "Have you previously worked for Globex Health, Globex Inc., or any of their affiliates?"
        )
        is False
    )
    assert ask("Are you a former employee of Example Corp or its subsidiaries?") is True
    assert ask("Have you ever been employed by Sample Labs?") is True  # the internship counts
    # Whole words only: "Example" is not "Examplify".
    assert ask("Are you a former employee of Examplify?") is False
    # A skill or a kind of workplace is not an employer: never a confident No.
    assert ask("Have you worked with FastAPI before?") is None
    assert ask("Have you worked in a startup?") is None
    assert ask("Have you worked for a fast-paced team?") is None
    # About someone else: asked.
    assert ask("Do you have relatives who are former employees of Example Corp?") is None


# --------------------------------------------------------------------------- location


async def test_preferred_location_from_the_profile() -> None:
    assert await _value(ScreeningQuestion(text="Preferred location")) == "Gurugram"
    offices = ScreeningQuestion(
        text="Please select the location(s) to which you are applying",
        field_type=FieldType.MULTISELECT,
        options=["Bengaluru", "Gurgaon", "Mumbai", "Pune"],
    )
    assert await _value(offices) == ["Gurgaon", "Pune"]
    single = offices.model_copy(update={"field_type": FieldType.SELECT})
    assert await _value(single) == "Gurgaon"
    elsewhere = single.model_copy(update={"options": ["Bengaluru", "Mumbai"]})
    assert await _value(elsewhere) is None
    assert await _value(ScreeningQuestion(text="Preferred location"), preferred_cities=[]) is None


# --------------------------------------------------------------------------- the fact step


async def test_the_fact_step_answers_from_the_fact_bank_and_saves_for_review() -> None:
    question = ScreeningQuestion(
        text="Have you built services with FastAPI in production?",
        field_type=FieldType.RADIO,
        options=["Yes", "No"],
    )
    driver = _driver({"kind": "fact"}, {"answer": "Yes", "evidence": ["skill-fastapi"]})
    saved = _Saved()
    answer = await SlotResolver(driver.run, saved).resolve(
        _provider(), question, member_id=MEMBER, country="IN"
    )
    assert answer is not None
    assert (answer.value, answer.source) == ("Yes", AnswerSource.AI_CHOSEN)
    (entry,) = saved.entries
    assert entry.origin is QaOrigin.AI_CHOSEN
    assert entry.review
    spec = driver.calls[1]
    assert spec.name == FACT_STEP
    assert not spec.tools
    facts = spec.input["member_facts"]
    assert isinstance(facts, dict)
    assert "skill-fastapi" in facts
    assert not any("asha.test@example.com" in str(v) for v in facts.values())


async def test_a_free_text_answer_must_be_the_facts_own_words() -> None:
    question = ScreeningQuestion(text="Name of the institution you graduated from")
    grounded = _driver({"kind": "fact"}, {"answer": "Example University", "evidence": ["edu-1"]})
    answer = await SlotResolver(grounded.run).resolve(_provider(), question, member_id=MEMBER)
    assert answer is not None
    assert answer.value == "Example University"
    invented = _driver({"kind": "fact"}, {"answer": "Globex Institute", "evidence": ["edu-1"]})
    assert await SlotResolver(invented.run).resolve(_provider(), question, member_id=MEMBER) is None


async def test_an_answer_citing_a_fact_the_member_does_not_have_is_refused() -> None:
    question = ScreeningQuestion(
        text="Do you hold a master's degree?", field_type=FieldType.RADIO, options=["Yes", "No"]
    )
    made_up = _driver({"kind": "fact"}, {"answer": "Yes", "evidence": ["edu-99"]})
    assert await SlotResolver(made_up.run).resolve(_provider(), question, member_id=MEMBER) is None
    no_evidence = _driver({"kind": "fact"}, {"answer": "Yes", "evidence": []})
    assert (
        await SlotResolver(no_evidence.run).resolve(_provider(), question, member_id=MEMBER) is None
    )
    not_offered = _driver({"kind": "fact"}, {"answer": "Maybe", "evidence": ["edu-1"]})
    assert (
        await SlotResolver(not_offered.run).resolve(_provider(), question, member_id=MEMBER) is None
    )


def test_sensitive_questions_never_reach_the_fact_step() -> None:
    for text in (
        "Gender",
        "Are you a protected veteran?",
        "Do you require visa sponsorship?",
        "Expected CTC",
        "How many years of experience do you have with Kafka?",
        "I certify that the information above is true",
        "Create a password",
        "Enter the OTP sent to your phone",
    ):
        assert not derivable(ScreeningQuestion(text=text)), text
    assert derivable(ScreeningQuestion(text="Have you worked with FastAPI?"))


async def test_a_sensitive_question_costs_no_fact_step() -> None:
    driver = _driver({"kind": "fact"}, {"answer": "Yes", "evidence": ["edu-1"]})
    question = ScreeningQuestion(
        text="Do you have a disability?", field_type=FieldType.RADIO, options=["Yes", "No"]
    )
    assert await SlotResolver(driver.run).resolve(_provider(), question, member_id=MEMBER) is None
    assert [c.name for c in driver.calls] == [SLOT_STEP]


# --------------------------------------------------------------------------- tier 1


class _Profiles:
    async def latest(self, member_id: str) -> Profile | None:
        return _profile() if member_id == MEMBER else None


class _FactBanks:
    async def latest(self, member_id: str) -> FactBank | None:
        return _bank() if member_id == MEMBER else None

    async def get(self, member_id: str, version: int) -> FactBank | None:
        del version
        return await self.latest(member_id)

    async def save(self, fact_bank: FactBank) -> FactBank:
        return fact_bank


def _providers(tmp_path: Path, driver: FakeDriver, saved: _Saved) -> AnswerProviders:
    providers = AnswerProviders(
        profiles=_Profiles(), qa_banks=FileQaBankStore(tmp_path), fact_banks=_FactBanks()
    )
    providers.resolver = SlotResolver(driver.run, saved)
    return providers


async def test_tier_one_runs_the_model_steps_for_a_required_question_only(tmp_path: Path) -> None:
    driver = _driver({"kind": "preference", "answer": "Yes"})
    saved = _Saved()
    providers = _providers(tmp_path, driver, saved)
    asked = ScreeningQuestion(
        text="Are you comfortable working in an onsite setting?",
        field_type=FieldType.RADIO,
        options=["Yes", "No"],
    )
    apply = providers.for_apply(MEMBER)
    assert await apply.answer(asked) is None  # optional: skipped, no model call
    assert not driver.calls
    required = asked.model_copy(update={"required": True})
    answer = await apply.answer(required)
    assert answer is not None
    assert (answer.value, answer.source) == ("Yes", AnswerSource.AI_CHOSEN)
    again = await apply.answer(required)  # asked twice in one job: one model call
    assert again == answer
    assert [c.name for c in driver.calls] == [SLOT_STEP]
    # The revive scan's provider never calls the model.
    assert await providers.for_member(MEMBER).answer(required) is None
    assert len(driver.calls) == 1


async def test_tier_one_waits_for_a_dropdowns_options(tmp_path: Path) -> None:
    driver = _driver({"kind": "preference", "answer": "Yes"})
    apply = _providers(tmp_path, driver, _Saved()).for_apply(MEMBER)
    unopened = ScreeningQuestion(
        text="Are you open to hybrid work?", field_type=FieldType.SELECT, required=True
    )
    assert await apply.answer(unopened) is None
    assert not driver.calls


# --------------------------------------------------------------------------- seen live, 6 Dec


async def test_years_in_total_come_from_the_roles_not_a_skill_default() -> None:
    # "... you have in total?" was read as years with a skill named "total", so the
    # member's default skill years answered it (right only by luck).
    total = "How many years of experience you have in total?"
    assert match_field(total, "IN") is FieldKey.TOTAL_EXPERIENCE
    java = "How many years of experience do you have in Java?"
    assert match_field(java, "IN") is FieldKey.SKILL_EXPERIENCE
    question = ScreeningQuestion(
        text=total,
        field_type=FieldType.SELECT,
        options=["0-4 years", "4-8 years", "8-12 years", "12+ years"],
        required=True,
    )
    # Example Corp from 2022-07 to today (the internship does not count): 4 whole years.
    answer = await _provider(standing_answers={"default_skill_years": "1"}).answer(
        question, country="IN"
    )
    assert answer is not None
    assert (answer.value, answer.source) == ("4-8 years", AnswerSource.FACT_BANK)
    # A dropdown whose options are not loaded yet gets no bare number to type.
    unopened = question.model_copy(update={"options": []})
    assert await _value(unopened) is None


async def test_a_portfolio_url_is_the_members_own_public_link() -> None:
    links = {"github": "https://github.com/asha-test", "linkedin": "https://linkedin.com/in/asha"}
    contact = ContactInfo(
        full_name="Asha Test", email="asha.test@example.com", city="Pune", country="IN", links=links
    )
    for text in (
        "Please enter your online portfolio URL",
        "Portfolio URL",
        "Your personal website",
        "Please provide your GitHub profile URL",
    ):
        assert await _value(ScreeningQuestion(text=text), contact=contact) == links["github"], text
    only_linkedin = contact.model_copy(update={"links": {"linkedin": links["linkedin"]}})
    portfolio = ScreeningQuestion(text="Please enter your online portfolio URL")
    assert await _value(portfolio, contact=only_linkedin) == links["linkedin"]
    own = contact.model_copy(update={"links": {**links, "portfolio": "https://asha.example"}})
    assert await _value(portfolio, contact=own) == "https://asha.example"
    # Someone else's website is not the member's.
    assert await _value(ScreeningQuestion(text="Company website"), contact=contact) is None


async def test_a_role_category_question_is_answered_from_the_current_role() -> None:
    question = ScreeningQuestion(
        text="Which role category most closely matches your current or recent position?",
        field_type=FieldType.SELECT,
        options=["Software Engineering", "Quality Assurance", "Sales", "Other"],
        required=True,
    )
    driver = _driver({"kind": "preference", "answer": "Software Engineering"})
    saved = _Saved()
    answer = await SlotResolver(driver.run, saved).resolve(
        _provider(), question, member_id=MEMBER, country="IN"
    )
    assert answer is not None
    assert (answer.value, answer.source) == ("Software Engineering", AnswerSource.AI_CHOSEN)
    # The model chose from the member's current role, which it was shown.
    context = driver.calls[0].input["member_context"]
    assert isinstance(context, dict)
    assert context["roles"] == [{"title": "Software Engineer", "employer": "Example Corp"}]
    (entry,) = saved.entries
    assert entry.review
    # Without "current" and with two roles, which role is meant is unknown: no model call.
    which = question.model_copy(update={"text": "Which job category matches your position?"})
    quiet = _driver({"kind": "preference", "answer": "Sales"})
    assert await SlotResolver(quiet.run).resolve(_provider(), which, member_id=MEMBER) is None
    assert not quiet.calls


async def test_under_age_is_no_for_an_adult() -> None:
    yes_no = ["Yes", "No"]
    for text in ("Are you under 18 years of age?", "Are you under the age of 18?"):
        question = ScreeningQuestion(text=text, field_type=FieldType.RADIO, options=yes_no)
        assert await _value(question) == "No", text
    adult = ScreeningQuestion(
        text="Are you at least 18 years of age?", field_type=FieldType.RADIO, options=yes_no
    )
    assert await _value(adult) == "Yes"
    no_facts = FactBank(member_id=MEMBER, version=1, items=[])
    under = ScreeningQuestion(
        text="Are you under 18 years of age?", field_type=FieldType.RADIO, options=yes_no
    )
    assert await _value(under, bank=no_facts) is None


async def test_languages_and_agreements_are_never_chosen_or_read_from_silence() -> None:
    # Not on record: the member is asked, never a level or a "No" the facts do not give.
    for text, options, chosen in (
        ("How well do you speak Hindi?", ["Native", "Fluent", "Basic"], "Native"),
        (
            "Are you currently subject to any type of agreement, such as a non-competition or "
            "non-solicitation, with another employer that may restrict your ability to perform "
            "the job for which you are applying?",
            ["Yes", "No"],
            "No",
        ),
    ):
        question = ScreeningQuestion(
            text=text, field_type=FieldType.SELECT, options=options, required=True
        )
        assert is_factual(question, "IN"), text
        assert not derivable(question, "IN"), text
        driver = _driver({"kind": "preference", "answer": chosen}, {"answer": chosen})
        resolver = SlotResolver(driver.run)
        assert await resolver.resolve(_provider(), question, member_id=MEMBER) is None
        assert [c.name for c in driver.calls] == [SLOT_STEP]
    # "Which programming languages ..." is still a fact-bank question.
    assert derivable(ScreeningQuestion(text="Which programming languages do you know?"))


async def test_a_sponsorship_question_for_another_country_is_asked() -> None:
    # The question names the United States; the member's record is for India only. Its
    # answer for India would be a false "No" about the US (BF13: the named country).
    question = ScreeningQuestion(
        text="Will you now or in the future require sponsorship for employment visa status "
        "(e.g., H-1B) to work legally in the United States?",
        field_type=FieldType.RADIO,
        options=["Yes", "No"],
    )
    india = WorkAuthorization(country="IN", needs_sponsorship=False, authorized=True, citizen=True)
    assert await _value(question, work_authorization=[india]) is None
    us = WorkAuthorization(country="US", needs_sponsorship=True, authorized=False)
    assert await _value(question, work_authorization=[india, us]) == "Yes"
