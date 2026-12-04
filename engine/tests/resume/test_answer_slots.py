"""Answer slots (ADR-0012): wording normalisation, model mapping to an existing answer,
AI-chosen preference answers, and the alias / review entries they leave in the Q&A bank.
Every model call is a FakeDriver: no network."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from snoozehire.contracts.driver import FakeDriver, ModelTier, StepResult, StepStatus
from snoozehire.contracts.resume import (
    AnswerSource,
    ContactInfo,
    FactKind,
    FieldType,
    Profile,
    QaEntry,
    QaOrigin,
    ScreeningQuestion,
)
from snoozehire.contracts.tools import JobTokenClaims, LookupAnswerInput, ToolContext, ToolName
from snoozehire.profile import LookupAnswerHandler, ProfileAnswerProvider, QaBank
from snoozehire.profile.answers import fit_answer
from snoozehire.profile.qa_bank import (
    critical_conflict,
    generic_wording,
    match_key,
    question_key,
)
from snoozehire.profile.slots import SLOT_STEP, SlotResolver, is_factual

from .conftest import fact, rich_bank

MEMBER = "asha"


def _profile(**extra: object) -> Profile:
    base: dict[str, object] = {
        "member_id": MEMBER,
        "version": 1,
        "contact": ContactInfo(
            full_name="Asha Test", email="asha.test@example.com", city="Pune", country="IN"
        ),
        "notice_period_days": 30,
        "willing_to_relocate": True,
    }
    base.update(extra)
    return Profile.model_validate(base)


def _bank() -> QaBank:
    bank = QaBank(MEMBER)
    bank.add("How did you hear about us?", "LinkedIn")
    bank.add("Are you open to working night shifts?", "Yes")
    return bank


def _provider(bank: QaBank | None = None, **extra: object) -> ProfileAnswerProvider:
    return ProfileAnswerProvider(
        _profile(**extra),
        bank if bank is not None else _bank(),
        fact_bank=rich_bank(),
        reference_date=date(2026, 12, 1),
    )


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


class _Saved:
    def __init__(self) -> None:
        self.entries: list[QaEntry] = []

    async def __call__(self, member_id: str, entry: QaEntry) -> None:
        assert member_id == MEMBER
        self.entries.append(entry)


def _decide(**output: object) -> FakeDriver:
    return FakeDriver([StepResult.ok(dict(output))])  # type: ignore[arg-type]


# --------------------------------------------------------------------------- normalisation


def test_match_key_reads_us_and_the_company_as_one_placeholder() -> None:
    saved = match_key("How did you hear about us?")
    assert match_key("Where did you hear about the company?") == saved
    asked = generic_wording("Where did you hear about Acme Labs Inc.?", "Acme Labs Inc.")
    assert match_key(asked) == saved
    assert generic_wording("Where did you hear about Acme?", "Acme Labs") == (
        "Where did you hear about the company?"
    )
    # "us" as a country stays a country.
    assert "us" in match_key("Are you authorised to work in the US?").split()
    # A company called like a country word is never stripped.
    assert generic_wording("Can you work in the UK?", "UK") == "Can you work in the UK?"


def test_question_key_is_unchanged() -> None:
    assert question_key("How did you hear about us?") == "how did you hear about us"


def test_bank_find_bridges_employer_wording_but_not_critical_words() -> None:
    bank = _bank()
    bank.add("Are you authorised to work in the US?", "Yes")
    found = bank.find(generic_wording("Where did you hear about Globex?", "Globex"))
    assert found is not None
    assert found.answer == "LinkedIn"
    assert bank.find("Where did you hear about the company?") is not None
    assert bank.find("Are you authorised to work in the UK?") is None
    assert bank.find("Are you not open to working night shifts?") is None


def test_critical_conflict() -> None:
    assert critical_conflict("Expected CTC?", "What is your current CTC?")
    assert critical_conflict("Authorised to work in the UK?", "Authorised to work in the US?")
    assert critical_conflict("Do you not need a visa?", "Do you need a visa?")
    assert not critical_conflict("In how many days can you join us?", "Notice period?")
    assert not critical_conflict("Where did you hear about us?", "How did you hear about us?")


# --------------------------------------------------------------------------- range options


def test_years_dropdown_with_single_year_and_unit_ranges() -> None:
    single = ScreeningQuestion(
        text="Please select your total years of professional experience:",
        field_type=FieldType.SELECT,
        options=["Select", "1 Year", "2 Years", "3 Years", "4 Years", "5+ Years"],
    )
    assert fit_answer(4.0, single) == "4 Years"
    assert fit_answer(7.0, single) == "5+ Years"
    spans = single.model_copy(update={"options": ["0 Years - 3 Years", "3 Years - 6 Years"]})
    assert fit_answer(4.0, spans) == "3 Years - 6 Years"


async def test_total_years_dropdown_is_answered_from_the_fact_bank() -> None:
    bank = rich_bank()
    bank = bank.model_copy(
        update={
            "items": [
                *bank.items,
                fact("role-9", FactKind.ROLE, "Engineer, Initech", start="2020-01", end="2022-06"),
            ]
        }
    )
    provider = ProfileAnswerProvider(
        _profile(), QaBank(MEMBER), fact_bank=bank, reference_date=date(2026, 12, 1)
    )
    question = ScreeningQuestion(
        text="Please select your total years of professional experience:",
        field_type=FieldType.SELECT,
        options=["1 Year", "2 Years", "3 Years", "4 Years", "5+ Years"],
    )
    answer = await provider.answer(question, country="IN")
    assert answer is not None
    assert answer.value == "5+ Years"


async def test_join_in_days_is_the_notice_period() -> None:
    answer = await _provider().answer(
        ScreeningQuestion(text="In how many days can you join us?", field_type=FieldType.NUMBER)
    )
    assert answer is not None
    assert answer.value == 30.0


# --------------------------------------------------------------------------- mapping


async def test_mapping_to_a_saved_answer_is_traced_and_saved_as_alias() -> None:
    provider = _provider()
    driver = _decide(kind="mapped", slot="qa:how did you hear about us")
    saved = _Saved()
    resolver = SlotResolver(driver.run, saved)
    question = ScreeningQuestion(
        text="What made you apply here: which site did you find this opening on?",
        field_type=FieldType.SELECT,
        options=["LinkedIn", "Indeed", "Other"],
    )
    answer = await resolver.resolve(provider, question, member_id=MEMBER, country="IN")
    assert answer is not None
    assert (answer.value, answer.source) == ("LinkedIn", AnswerSource.MAPPED)
    spec = driver.calls[0]
    assert spec.name == SLOT_STEP
    assert spec.model_tier is ModelTier.CHEAP
    assert not spec.tools
    assert "question" in spec.untrusted_keys
    assert "slots" in spec.untrusted_keys
    slots = spec.input["slots"]
    assert isinstance(slots, dict)
    assert "qa:how did you hear about us" in slots
    assert "LinkedIn" not in str(slots)  # questions only, never the answers
    assert "asha.test@example.com" not in str(spec.input)
    (alias,) = saved.entries
    assert alias.origin is QaOrigin.MAPPED
    assert alias.alias_of == "qa:how did you hear about us"
    assert not alias.review
    # Next time it is an exact hit, with no model call.
    again = await provider.answer(question, country="IN")
    assert again is not None
    assert (again.value, again.source) == ("LinkedIn", AnswerSource.MAPPED)


async def test_field_alias_follows_the_profile() -> None:
    bank = _bank()
    driver = _decide(kind="mapped", slot="field:notice_period")
    saved = _Saved()
    question = ScreeningQuestion(text="By when could you come on board with the team (days)?")
    answer = await SlotResolver(driver.run, saved).resolve(
        _provider(bank), question, member_id=MEMBER, country="IN"
    )
    assert answer is not None
    assert answer.source is AnswerSource.MAPPED
    (alias,) = saved.entries
    assert alias.alias_of == "field:notice_period"
    # The member changes their notice period: the alias follows, it is not a copy.
    later = _provider(bank, notice_period_days=0)
    again = await later.answer(question)
    assert again is not None
    assert again.source is AnswerSource.MAPPED
    assert again.value in {0.0, "0 days"}


async def test_a_slot_that_was_not_offered_or_crosses_a_critical_word_is_refused() -> None:
    provider = _provider()
    made_up = _decide(kind="mapped", slot="qa:something invented")
    question = ScreeningQuestion(text="Which site did you find us on?")
    assert await SlotResolver(made_up.run).resolve(provider, question, member_id=MEMBER) is None
    bank = _bank()
    bank.add("Are you authorised to work in the US?", "Yes")
    crossing = _decide(kind="mapped", slot="qa:are you authorised to work in the us")
    uk = ScreeningQuestion(text="Do you hold the right to live and work in the UK?")
    assert await SlotResolver(crossing.run).resolve(_provider(bank), uk, member_id=MEMBER) is None


async def test_a_mapped_answer_that_does_not_fit_the_options_is_refused() -> None:
    driver = _decide(kind="mapped", slot="qa:how did you hear about us")
    question = ScreeningQuestion(
        text="Source of application",
        field_type=FieldType.RADIO,
        options=["Job fair", "Newspaper"],
    )
    assert await SlotResolver(driver.run).resolve(_provider(), question, member_id=MEMBER) is None


# --------------------------------------------------------------------------- preference / fact


def test_preference_versus_fact_split() -> None:
    def q(text: str) -> ScreeningQuestion:
        return ScreeningQuestion(text=text)

    for fact_q in (
        "Are you legally authorised to work in India?",
        "Do you hold a bachelor's degree in computer science?",
        "Have you ever been convicted of a criminal offence?",
        "What is your current CTC?",
        "What is the value of your unvested RSUs?",
        "How many years of experience do you have with Kafka?",
        "What is your gender?",
        "What is your notice period?",
        "Do you have an AWS certification?",
    ):
        assert is_factual(q(fact_q), "IN"), fact_q
    for pref_q in (
        "Are you willing to relocate to Bengaluru?",
        "Are you open to working night shifts?",
        "What is your expected CTC?",
        "Are you open to a contract role?",
        "Is your notice period negotiable?",
        "Are you comfortable with a hybrid work model?",
        "How did you hear about this role?",
    ):
        assert not is_factual(q(pref_q), "IN"), pref_q


async def test_preference_is_chosen_traced_and_saved_for_review() -> None:
    driver = _decide(kind="preference", answer="Yes")
    saved = _Saved()
    provider = _provider()
    question = ScreeningQuestion(
        text="Are you comfortable with rotational shifts including weekends?",
        field_type=FieldType.RADIO,
        options=["Yes", "No"],
    )
    answer = await SlotResolver(driver.run, saved).resolve(
        provider, question, member_id=MEMBER, country="IN"
    )
    assert answer is not None
    assert (answer.value, answer.source) == ("Yes", AnswerSource.AI_CHOSEN)
    (entry,) = saved.entries
    assert entry.origin is QaOrigin.AI_CHOSEN
    assert entry.review
    assert entry.answer == "Yes"
    assert entry.alias_of is None
    # Reused next time (still flagged as the AI's choice until the member confirms it).
    again = await provider.answer(question, country="IN")
    assert again is not None
    assert again.source is AnswerSource.AI_CHOSEN


async def test_a_fact_is_never_chosen_even_if_the_model_calls_it_a_preference() -> None:
    driver = _decide(kind="preference", answer="Yes")
    saved = _Saved()
    question = ScreeningQuestion(
        text="Do you hold a valid work visa for Germany?",
        field_type=FieldType.RADIO,
        options=["Yes", "No"],
    )
    answer = await SlotResolver(driver.run, saved).resolve(
        _provider(), question, member_id=MEMBER, country="DE"
    )
    assert answer is None
    assert saved.entries == []


async def test_fact_kind_and_off_list_choice_and_failures_give_nothing() -> None:
    question = ScreeningQuestion(
        text="Are you open to travel up to 50%?", field_type=FieldType.SELECT, options=["Yes", "No"]
    )
    for driver in (
        _decide(kind="fact"),
        _decide(kind="none"),
        _decide(kind="preference", answer="Maybe"),
        FakeDriver([StepResult.failed(StepStatus.TIMEOUT, "slow")]),
        FakeDriver([StepResult.ok({"kind": "mapped", "unexpected": 1})]),
    ):
        assert await SlotResolver(driver.run).resolve(_provider(), question, member_id=MEMBER) is (
            None
        )


async def test_bank_insert_never_overwrites() -> None:
    bank = _bank()
    entry = QaEntry(
        key="how did you hear about us",
        question="How did you hear about us?",
        answer="Indeed",
        origin=QaOrigin.AI_CHOSEN,
        review=True,
    )
    assert not bank.insert(entry)
    assert bank.get("how did you hear about us") is not None
    found = bank.get("how did you hear about us")
    assert found is not None
    assert found.answer == "LinkedIn"


# --------------------------------------------------------------------------- tool handler


async def test_lookup_answer_uses_the_resolver_and_records_the_answer() -> None:
    provider = _provider()
    recorded: list[tuple[str, object]] = []
    missed: list[str] = []

    async def providers(member_id: str) -> ProfileAnswerProvider:
        return provider

    async def on_answer(ctx: ToolContext, question: str, value: object) -> None:
        recorded.append((question, value))

    async def on_miss(member_id: str, question: ScreeningQuestion, country: str | None) -> None:
        missed.append(question.text)

    driver = _decide(kind="preference", answer="Yes")
    handler = LookupAnswerHandler(
        providers,
        on_answer=on_answer,  # type: ignore[arg-type]
        on_miss=on_miss,
        resolver=SlotResolver(driver.run),
    )
    question = ScreeningQuestion(
        text="Are you open to a fixed-term contract role?",
        field_type=FieldType.RADIO,
        options=["Yes", "No"],
    )
    out = await handler(_ctx(), LookupAnswerInput(question=question))
    assert out.found
    assert out.answer is not None
    assert out.answer.source is AnswerSource.AI_CHOSEN
    assert recorded == [(question.text, "Yes")]
    assert missed == []


async def test_lookup_answer_strips_the_employer_name_without_a_model_call() -> None:
    provider = _provider()

    async def providers(member_id: str) -> ProfileAnswerProvider:
        return provider

    driver = FakeDriver()
    handler = LookupAnswerHandler(
        providers, job_company=lambda ctx: "Globex Corp", resolver=SlotResolver(driver.run)
    )
    question = ScreeningQuestion(
        text="Where did you hear about Globex?",
        field_type=FieldType.SELECT,
        options=["LinkedIn", "Naukri", "Other"],
    )
    out = await handler(_ctx(), LookupAnswerInput(question=question))
    assert out.found
    assert out.answer is not None
    assert out.answer.value == "LinkedIn"
    assert driver.calls == []


async def test_lookup_answer_fact_still_misses() -> None:
    provider = _provider()
    missed: list[str] = []

    async def providers(member_id: str) -> ProfileAnswerProvider:
        return provider

    async def on_miss(member_id: str, question: ScreeningQuestion, country: str | None) -> None:
        missed.append(question.text)

    handler = LookupAnswerHandler(
        providers, on_miss=on_miss, resolver=SlotResolver(_decide(kind="fact").run)
    )
    question = ScreeningQuestion(text="What was your final year GPA?")
    out = await handler(_ctx(), LookupAnswerInput(question=question))
    assert not out.found
    assert missed == [question.text]


async def test_a_fact_is_never_mapped_to_a_different_fact() -> None:
    bank = _bank()
    bank.add("How many years of experience do you have with Java?", "5")
    bank.add("Do you have a GCP certification?", "Yes")
    bank.add("Are you okay with a 1 year service bond?", "Yes")
    cases = [
        ("qa:how many years of experience do you have with java", "Years worked with Kafka?"),
        ("qa:do you have a gcp certification", "Do you have an AWS certification?"),
        ("qa:are you okay with a 1 year service bond", "Are you okay with a 2 year bond?"),
    ]
    for slot, text in cases:
        driver = _decide(kind="mapped", slot=slot)
        question = ScreeningQuestion(text=text)
        answer = await SlotResolver(driver.run).resolve(
            _provider(bank), question, member_id=MEMBER, country="IN"
        )
        assert answer is None, text
