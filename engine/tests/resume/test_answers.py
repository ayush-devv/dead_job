"""Converters (BF12), work authorisation (BF13), country packs (ON4) and the answer
provider (ON3, ON8, BF10, BF11), plus the lookup_answer tool handler (TM2)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta

import pytest

from snoozehire.contracts.errors import MemberScopeViolation, ToolAuthError
from snoozehire.contracts.jobs import Salary, SalaryInterval
from snoozehire.contracts.resume import (
    Answer,
    AnswerProvider,
    AnswerSource,
    ContactInfo,
    FactKind,
    FieldType,
    Profile,
    ScreeningQuestion,
    WorkAuthorization,
)
from snoozehire.contracts.tools import (
    JobTokenClaims,
    LookupAnswerInput,
    ToolContext,
    ToolHandler,
    ToolName,
)
from snoozehire.profile import (
    EEO_DEFAULT,
    CurrencyConverter,
    LookupAnswerHandler,
    ProfileAnswerProvider,
    QaBank,
    answer_authorization,
    eligible,
    fit_answer,
    pack_for,
    parse_money,
    register_tools,
)
from snoozehire.profile.answers import COMMUTE_TO_TARGET_CITIES, DEFAULT_SKILL_YEARS, current_role
from snoozehire.profile.converters import (
    annual_to_interval,
    days_to_months,
    days_to_weeks,
    format_lakhs,
    from_lakhs,
    interval_to_annual,
    months_to_days,
    to_lakhs,
    weeks_to_days,
)
from snoozehire.profile.country_packs import FieldKey, currency_for, match_field
from snoozehire.profile.work_auth import AuthQuestion, classify, country_in

from .conftest import fact, rich_bank

# --------------------------------------------------------------------------- converters


def test_lakhs_and_intervals() -> None:
    assert to_lakhs(1_200_000) == 12
    assert from_lakhs(12.5) == 1_250_000
    assert format_lakhs(1_250_000) == "12.5"
    assert format_lakhs(1_200_000) == "12"
    assert interval_to_annual(100_000, SalaryInterval.MONTH) == 1_200_000
    assert annual_to_interval(1_200_000, SalaryInterval.MONTH) == 100_000
    assert interval_to_annual(50, SalaryInterval.HOUR) == 104_000


def test_notice_conversions() -> None:
    assert days_to_weeks(14) == 2
    assert days_to_months(60) == 2
    assert weeks_to_days(2.5) == 18
    assert months_to_days(1.5) == 45


@pytest.mark.parametrize(
    ("text", "amount", "currency", "interval"),
    [
        ("12 LPA", 1_200_000, "INR", SalaryInterval.YEAR),
        ("\u20b915,00,000", 1_500_000, "INR", SalaryInterval.YEAR),
        ("12.5 lakhs per annum", 1_250_000, "INR", SalaryInterval.YEAR),
        ("1.2 crore", 12_000_000, "INR", SalaryInterval.YEAR),
        ("$120k", 120_000, "USD", SalaryInterval.YEAR),
        ("\u20ac5,000 per month", 5_000, "EUR", SalaryInterval.MONTH),
        ("45 USD/hour", 45, "USD", SalaryInterval.HOUR),
    ],
)
def test_parse_money(text: str, amount: float, currency: str, interval: SalaryInterval) -> None:
    money = parse_money(text)
    assert money is not None
    assert money.amount == pytest.approx(amount)
    assert money.currency == currency
    assert money.interval is interval


def test_parse_money_defaults_and_none() -> None:
    money = parse_money("90000", default_currency="GBP")
    assert money is not None
    assert money.currency == "GBP"
    assert money.annual() == 90_000
    assert parse_money("no numbers here") is None


def test_currency_converter_needs_rates() -> None:
    assert CurrencyConverter().convert(100, "USD", "INR") is None
    assert CurrencyConverter().convert(100, "USD", "usd") == 100
    rates = CurrencyConverter({"USD": 1.0, "INR": 0.0125})
    assert rates.convert(100, "USD", "INR") == pytest.approx(8000)
    salary = Salary(min_amount=10_000, currency="USD", interval=SalaryInterval.MONTH)
    assert rates.salary_in(salary, "INR") == (pytest.approx(9_600_000), None)
    assert CurrencyConverter().salary_in(salary, "INR") is None


# --------------------------------------------------------------------------- work authorisation


def profile(**extra: object) -> Profile:
    base: dict[str, object] = {
        "member_id": "asha",
        "version": 1,
        "contact": ContactInfo(
            full_name="Asha Test", email="asha.test@example.com", city="Pune", country="IN"
        ),
        "work_authorization": [
            WorkAuthorization(country="IN", needs_sponsorship=False, authorized=True, citizen=True),
            WorkAuthorization(country="US", needs_sponsorship=True, authorized=False),
        ],
        "notice_period_days": 30,
        "current_pay": Salary(min_amount=1_800_000, currency="INR"),
        "expected_pay": Salary(min_amount=2_400_000, currency="INR"),
        "willing_to_relocate": True,
        "standing_answers": {
            "eeo_gender": "Prefer not to say",
            "how did you hear about us": "LinkedIn",
        },
    }
    base.update(extra)
    return Profile.model_validate(base)


@pytest.mark.parametrize(
    ("question", "kind"),
    [
        ("Will you now or in the future require visa sponsorship?", AuthQuestion.SPONSORSHIP),
        (
            "Are you legally authorized to work in the US without sponsorship?",
            AuthQuestion.SPONSORSHIP,
        ),
        ("Are you legally authorized to work in the United States?", AuthQuestion.AUTHORIZED),
        ("Do you have the right to work in the UK?", AuthQuestion.AUTHORIZED),
        ("Are you a citizen of India?", AuthQuestion.CITIZENSHIP),
        ("What is your notice period?", None),
    ],
)
def test_classify_sponsorship_first(question: str, kind: AuthQuestion | None) -> None:
    assert classify(question) is kind


def test_country_detection() -> None:
    assert country_in("Are you authorized to work in the US?") == "US"
    assert country_in("Can you work in the United States?") == "US"
    assert country_in("Tell us about yourself") is None
    assert country_in("Right to work in the UK") == "GB"


def test_answer_authorization_per_country() -> None:
    p = profile()
    assert answer_authorization(p, "Will you require sponsorship?", "IN") is False
    assert answer_authorization(p, "Will you require sponsorship?", "US") is True
    assert answer_authorization(p, "Are you authorized to work in the US?", "IN") is False
    assert (
        answer_authorization(p, "Are you authorized to work in the US without sponsorship?", None)
        is False
    )
    assert answer_authorization(p, "Can you work in India without sponsorship?", None) is True
    assert answer_authorization(p, "Are you a citizen?", "IN") is True
    assert answer_authorization(p, "Are you authorized to work in Germany?", None) is None
    assert answer_authorization(p, "Are you authorized to work here?", None) is None


def test_eligible_is_a_hard_filter() -> None:
    p = profile()
    assert eligible(p, "IN") is True
    assert eligible(p, "US") is False
    assert eligible(p, "US", sponsorship_offered=True) is True
    assert eligible(p, "DE") is None


# --------------------------------------------------------------------------- country packs


def test_packs() -> None:
    india = pack_for("in")
    assert india is not None
    assert india.code == "IN"
    us = pack_for("US")
    assert us is not None
    assert us.eeo_questions
    eu = pack_for("DE")
    assert eu is not None
    assert eu.gdpr_consent
    assert pack_for("BR") is None
    assert pack_for(None) is None
    assert currency_for("DE") == "EUR"
    assert currency_for("GB") == "GBP"
    assert currency_for("SE") is None


@pytest.mark.parametrize(
    ("question", "country", "key"),
    [
        ("What is your current CTC?", "IN", FieldKey.CURRENT_PAY),
        ("Expected CTC (in LPA)", "IN", FieldKey.EXPECTED_PAY),
        ("What are your salary expectations?", "GB", FieldKey.EXPECTED_PAY),
        ("What is your notice period?", "IN", FieldKey.NOTICE_PERIOD),
        ("Are you willing to relocate?", "US", FieldKey.RELOCATION),
        ("What is your gender?", "US", FieldKey.EEO),
        ("I consent to the processing of my personal data", "DE", FieldKey.GDPR_CONSENT),
        ("How many years of experience do you have with Python?", "IN", FieldKey.SKILL_EXPERIENCE),
        ("Total years of experience", "IN", FieldKey.TOTAL_EXPERIENCE),
        ("Where are you currently based?", "IN", FieldKey.CURRENT_CITY),
        ("Why do you want this job?", "IN", None),
    ],
)
def test_match_field(question: str, country: str, key: FieldKey | None) -> None:
    assert match_field(question, country) is key


# --------------------------------------------------------------------------- answers


def provider(p: Profile | None = None, **extra: object) -> ProfileAnswerProvider:
    qa = QaBank("asha")
    qa.add("Are you willing to work night shifts?", "No")
    return ProfileAnswerProvider(
        p or profile(),
        qa,
        fact_bank=rich_bank(),
        reference_date=date(2026, 11, 29),
        **extra,  # type: ignore[arg-type]
    )


def q(
    text: str,
    field_type: FieldType = FieldType.TEXT,
    options: list[str] | None = None,
    **extra: object,
) -> ScreeningQuestion:
    return ScreeningQuestion.model_validate(
        {"text": text, "field_type": field_type, "options": options or [], **extra}
    )


async def ask(
    text: str,
    *args: object,
    country: str | None = "IN",
    p: ProfileAnswerProvider | None = None,
    **kw: object,
) -> Answer | None:
    return await (p or provider()).answer(q(text, *args, **kw), country=country)  # type: ignore[arg-type]


def test_provider_protocol_and_scope() -> None:
    assert isinstance(provider(), AnswerProvider)
    with pytest.raises(MemberScopeViolation):
        ProfileAnswerProvider(profile(), QaBank("someone-else"))


async def test_standing_answer_first() -> None:
    answer = await ask("How did you hear about us?")
    assert answer is not None
    assert (answer.value, answer.source) == ("LinkedIn", AnswerSource.STANDING_ANSWER)


async def test_work_authorization_answers_and_options() -> None:
    answer = await ask(
        "Will you require visa sponsorship?", FieldType.RADIO, ["Yes", "No"], country="US"
    )
    assert answer is not None
    assert answer.value == "Yes"
    india = await ask(
        "Will you require visa sponsorship?", FieldType.RADIO, ["Yes", "No"], country="IN"
    )
    assert india is not None
    assert india.value == "No"
    assert await ask("Are you authorized to work in Germany?", country="DE") is None


async def test_eeo_defaults_to_prefer_not_to_say() -> None:
    options = ["Male", "Female", "Non-binary", "Decline to self-identify"]
    answer = await ask("What is your gender?", FieldType.SELECT, options, country="US")
    assert answer is not None
    assert answer.value == "Decline to self-identify"
    race = await ask(
        "Please select your race",
        FieldType.SELECT,
        ["Asian", "White", "I don't wish to answer"],
        country="US",
    )
    assert race is not None
    assert (race.value, race.source) == ("I don't wish to answer", AnswerSource.DEFAULT)
    free_text = await ask("Veteran status", country="US")
    assert free_text is not None
    assert free_text.value == EEO_DEFAULT


async def test_notice_period_conversions() -> None:
    weeks = await ask("Notice period in weeks", FieldType.NUMBER)
    assert weeks is not None
    assert (weeks.value, weeks.source) == (pytest.approx(4.3), AnswerSource.CONVERTED)
    months = await ask("What is your notice period (months)?")
    assert months is not None
    assert months.value == "1"
    days = await ask("Notice period", FieldType.NUMBER)
    assert days is not None
    assert days.value == 30.0
    text = await ask("What is your notice period?")
    assert text is not None
    assert text.value == "30 days"


async def test_pay_in_lakhs_and_monthly() -> None:
    ctc = await ask("What is your current CTC (in lakhs)?", FieldType.NUMBER)
    assert ctc is not None
    assert (ctc.value, ctc.source) == (18.0, AnswerSource.CONVERTED)
    expected = await ask("Expected CTC")
    assert expected is not None
    assert expected.value == "24"
    monthly = await ask("Expected salary per month (INR)", FieldType.NUMBER)
    assert monthly is not None
    assert monthly.value == 200_000.0


async def test_pay_in_another_currency_needs_rates() -> None:
    assert (
        await ask("What are your salary expectations in USD?", FieldType.NUMBER, country="US")
        is None
    )
    with_rates = provider(converter=CurrencyConverter({"USD": 1.0, "INR": 0.0125}))
    answer = await ask(
        "What are your salary expectations in USD?", FieldType.NUMBER, country="US", p=with_rates
    )
    assert answer is not None
    assert answer.value == 30_000.0


async def test_relocation_city_and_experience() -> None:
    relocate = await ask("Are you willing to relocate?", FieldType.RADIO, ["Yes", "No"])
    assert relocate is not None
    assert relocate.value == "Yes"
    city = await ask("Where are you currently based?")
    assert city is not None
    assert city.value == "Pune"
    python = await ask("How many years of experience do you have with Python?", FieldType.NUMBER)
    assert python is not None
    assert (python.value, python.source) == (4.0, AnswerSource.FACT_BANK)
    total = await ask("Total years of experience", FieldType.NUMBER)
    assert total is not None
    assert total.value == 4.0
    # Docker has no recorded years: never estimated, so the job parks.
    assert (
        await ask("How many years of experience do you have with Docker?", FieldType.NUMBER) is None
    )


async def test_gdpr_consent_only_from_standing_answer() -> None:
    assert (
        await ask(
            "I consent to the processing of my personal data", FieldType.CHECKBOX, country="DE"
        )
        is None
    )
    p = profile(standing_answers={"gdpr_consent": "yes"})
    answer = await ask(
        "I consent to the processing of my personal data",
        FieldType.CHECKBOX,
        country="DE",
        p=provider(p),
    )
    assert answer is not None
    assert answer.value is True


async def test_qa_bank_fallback_and_learning() -> None:
    p = provider()
    night = await ask("Are you willing to work night shifts?", FieldType.RADIO, ["Yes", "No"], p=p)
    assert night is not None
    assert (night.value, night.source) == ("No", AnswerSource.QA_BANK)
    assert await ask("Do you own a car?", p=p) is None
    p.learn(q("Do you own a car?"), "No")
    learnt = await ask("Do you own a car?", p=p)
    assert learnt is not None
    assert learnt.value == "No"
    from snoozehire.profile import QaConflict

    with pytest.raises(QaConflict):
        p.learn(q("Do you own a car?"), "Yes")


async def test_unfittable_answers_park() -> None:
    # Standing answer "LinkedIn" is not among the options: ask, never pick one.
    assert await ask("How did you hear about us?", FieldType.SELECT, ["Indeed", "Referral"]) is None
    assert await ask("How did you hear about us?", max_length=3) is None
    assert await ask("Upload your CV", FieldType.FILE) is None


def test_fit_answer_shapes() -> None:
    assert fit_answer(True, q("x", FieldType.CHECKBOX)) is True
    assert fit_answer("yes", q("x", FieldType.CHECKBOX)) is True
    assert fit_answer("maybe", q("x", FieldType.CHECKBOX)) is None
    assert fit_answer("12", q("x", FieldType.NUMBER)) == 12.0
    assert fit_answer("twelve", q("x", FieldType.NUMBER)) is None
    assert fit_answer(
        ["Python", "Go"], q("x", FieldType.MULTISELECT, ["python", "go", "rust"])
    ) == ["python", "go"]
    assert fit_answer(["Java"], q("x", FieldType.MULTISELECT, ["python"])) is None
    assert fit_answer(3.0, q("x")) == "3"
    assert fit_answer(["a", "b"], q("x")) == "a, b"
    assert fit_answer(False, q("x")) == "No"
    assert fit_answer("Bengaluru", q("x", FieldType.SELECT)) == "Bengaluru"
    assert fit_answer("Pune", q("x", FieldType.SELECT, ["Pune ", "Mumbai"])) == "Pune "


# --------------------------------------------------------------------------- tool handler


def ctx(
    member_id: str = "asha", tools: frozenset[ToolName] = frozenset({ToolName.LOOKUP_ANSWER})
) -> ToolContext:
    now = datetime.now(UTC)
    return ToolContext(
        claims=JobTokenClaims(
            token_id="tok-1",
            member_id=member_id,
            opportunity_id="opp-1",
            tools=tools,
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
        )
    )


class _Registry:
    def __init__(self) -> None:
        self.handlers: dict[ToolName, object] = {}

    def register(self, name: ToolName, handler: object) -> None:
        if name in self.handlers:
            raise ValueError(name)
        self.handlers[name] = handler


async def test_lookup_answer_is_scoped_to_the_token_member() -> None:
    asked: list[str] = []
    misses: list[tuple[str, str]] = []

    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        asked.append(member_id)
        return provider() if member_id == "asha" else None

    async def on_miss(member_id: str, question: ScreeningQuestion, country: str | None) -> None:
        del country
        misses.append((member_id, question.text))

    handler = LookupAnswerHandler(providers, on_miss=on_miss)
    assert isinstance(handler, ToolHandler)
    found = await handler(
        ctx(), LookupAnswerInput(question=q("How did you hear about us?"), country="IN")
    )
    assert found.found
    assert found.answer is not None
    assert found.answer.value == "LinkedIn"
    other = await handler(ctx("ravi"), LookupAnswerInput(question=q("How did you hear about us?")))
    assert not other.found
    assert asked == ["asha", "ravi"]
    missing = await handler(ctx(), LookupAnswerInput(question=q("Do you own a boat?")))
    assert not missing.found
    assert misses == [("ravi", "How did you hear about us?"), ("asha", "Do you own a boat?")]


async def test_lookup_answer_checks_the_token() -> None:
    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        del member_id
        return provider()

    handler = LookupAnswerHandler(providers)
    with pytest.raises(ToolAuthError):
        await handler(ctx(tools=frozenset({ToolName.OBSERVE})), LookupAnswerInput(question=q("x")))


def test_register_tools() -> None:
    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        del member_id
        return None

    registry = _Registry()
    register_tools(registry, providers)  # type: ignore[arg-type]
    assert set(registry.handlers) == {ToolName.LOOKUP_ANSWER}


async def test_lookup_answer_says_where_the_engine_found_the_job() -> None:
    """A member with no saved answer: "How did you hear about us?" is answered with where
    the engine found this job (a fact), never another member's or a guess."""

    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        del member_id
        return None  # nothing saved for anyone

    seen: list[str] = []

    def found_on(context: ToolContext) -> str | None:
        seen.append(context.claims.member_id)
        return "LinkedIn"

    handler = LookupAnswerHandler(providers, found_on=found_on)
    heard = await handler(ctx(), LookupAnswerInput(question=q("How did you hear about us?")))
    assert heard.found
    assert heard.answer is not None
    assert heard.answer.value == "LinkedIn"
    assert heard.answer.source is AnswerSource.JOB
    other = await handler(ctx(), LookupAnswerInput(question=q("Do you own a boat?")))
    assert not other.found
    assert seen == ["asha", "asha"]


@pytest.mark.parametrize("key", [None, "phone_country_code"])
async def test_a_phone_country_code_select_is_answered_from_the_contact_country(
    key: str | None,
) -> None:
    """Seen live on LinkedIn Easy Apply: "Phone country code" with options like "India
    (+91)" was read as the country of residence ("India"), which fits no option, so the
    job waited for the member. The calling code comes from the contact country."""
    data: dict[str, object] = {
        "text": "Phone country code",
        "field_type": FieldType.SELECT,
        "options": ["Select an option", "India (+91)", "United States (+1)"],
    }
    if key:
        data["key"] = key
    question = ScreeningQuestion.model_validate(data)
    answer = await provider().answer(question)
    assert answer is not None
    assert answer.value == "India (+91)"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Seen live: "Databases" is a family, not one skill; the most years recorded for
        # any database in the fact bank answers it.
        ("How many years of work experience do you have with Databases?", 3.0),
        ("Years of experience with relational databases", 3.0),
        # A family with no years recorded for any member skill: ask, never guess.
        ("How many years of experience with cloud platforms?", None),
    ],
)
async def test_years_with_a_skill_family(text: str, expected: float | None) -> None:
    answer = await provider().answer(ScreeningQuestion(text=text))
    years = float(str(answer.value)) if answer is not None else None
    assert years == expected


@pytest.mark.parametrize("text", ["Country/Region of Residence", "Country of residence", "Country"])
async def test_country_of_residence_with_region_wording(text: str) -> None:
    """Seen live on SuccessFactors: "Country/Region of Residence" was read as a
    "region of" question and left unanswered."""
    answer = await provider().answer(ScreeningQuestion(text=text))
    assert answer is not None
    assert answer.value == "India"


@pytest.mark.parametrize(
    "text", ["Country/Region of Residence:", "Country/Region of Residence:*", "* Country:"]
)
async def test_a_label_with_a_colon_is_read_by_its_words(text: str) -> None:
    """Seen live on SuccessFactors: every label ends in a colon ("Country/Region of
    Residence:"), and the rules, which end at the words, answered none of them."""
    question = ScreeningQuestion(
        text=text, field_type=FieldType.SELECT, options=["- Select -", "Iceland", "India"]
    )
    answer = await provider().answer(question)
    assert answer is not None
    assert answer.value == "India"


async def test_successfactors_country_region_code_is_the_phone_calling_code() -> None:
    """Seen live: "Country/Region Code:" next to "Phone Number:" on a SuccessFactors
    account form. It is answered only from options that offer the calling code."""
    codes = ["- Select -", "Iceland (+354)", "India (+91)", "Indonesia (+62)"]
    question = ScreeningQuestion(
        text="Country/Region Code:", field_type=FieldType.SELECT, options=codes
    )
    answer = await provider().answer(question)
    assert answer is not None
    assert answer.value == "India (+91)"
    # A list of country codes like "IN" offers no calling code: ask, never guess.
    isos = question.model_copy(update={"options": ["- Select -", "IN", "IS"]})
    assert await provider().answer(isos) is None
    # As free text the label could mean "IN" or "+91": ask.
    assert await provider().answer(ScreeningQuestion(text="Country/Region Code")) is None


async def test_lookup_reads_a_colon_label_for_how_you_heard() -> None:
    """The job-source answer is read through the same plain label as the others."""

    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        del member_id
        return provider()

    def found_on(context: ToolContext) -> str | None:
        del context
        return "LinkedIn"

    handler = LookupAnswerHandler(providers, found_on=found_on)
    question = ScreeningQuestion(
        text="Source:", field_type=FieldType.SELECT, options=["Indeed", "LinkedIn", "Other"]
    )
    result = await handler(ctx(), LookupAnswerInput(question=question))
    assert result.found
    assert result.answer is not None
    assert result.answer.value == "LinkedIn"


# Two lookup_answer calls a live run sent on a SuccessFactors account form, recovered
# from their audit digests: dropdowns named by ref, without their options, one of them
# reworded by the model ("Country/Region Code (phone)" for "Country/Region Code:").
_RESIDENCE_CALL = {
    "text": "Country/Region of Residence",
    "field_type": "select",
    "target": "e18",
    "required": True,
    "key": "country",
}
_PHONE_CODE_CALL = {
    "text": "Country/Region Code (phone)",
    "field_type": "select",
    "target": "e16",
    "required": True,
    "key": "phone_country_code",
}
_SHOWN = {
    "e16": ("Country/Region Code:", ["- Select -", "Iceland (+354)", "India (+91)", "Iran (+98)"]),
    "e18": ("Country/Region of Residence:", ["- Select -", "Iceland", "India", "Indonesia"]),
    "e20": ("Notification:", ["- Select -"]),
}


def _lookup_handler(*, page: bool) -> LookupAnswerHandler:
    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        del member_id
        return provider()

    def field_choices(context: ToolContext, ref: str) -> tuple[str, list[str]] | None:
        del context
        return _SHOWN.get(ref)

    return LookupAnswerHandler(providers, field_choices=field_choices if page else None)


async def _value(handler: LookupAnswerHandler, call: Mapping[str, object]) -> object:
    question = ScreeningQuestion.model_validate(call)
    result = await handler(ctx(), LookupAnswerInput(question=question))
    return result.answer.value if result.answer is not None else None


async def test_a_dropdown_asked_by_ref_gets_its_options_from_the_page() -> None:
    """Seen live: both dropdowns parked the job although the member's country answers
    them; the options the page showed now come from the run's own snapshot."""
    handler = _lookup_handler(page=True)
    assert await _value(handler, _RESIDENCE_CALL) == "India"
    assert await _value(handler, _PHONE_CODE_CALL) == "India (+91)"


async def test_a_dropdown_without_options_from_the_page_keeps_the_safe_answers() -> None:
    """No page snapshot, an unknown ref, or a list of placeholders only: the country is
    still given as free text (chosen by its label on the page), and the ambiguous
    "Country/Region Code" is still asked, never typed as "+91"."""
    for handler in (_lookup_handler(page=False), _lookup_handler(page=True)):
        unknown = {**_PHONE_CODE_CALL, "target": "e99"}
        placeholders = {**_PHONE_CODE_CALL, "target": "e20"}
        assert await _value(handler, {**_RESIDENCE_CALL, "target": "e99"}) == "India"
        assert await _value(handler, unknown) is None
        assert await _value(handler, placeholders) is None
    assert await _value(_lookup_handler(page=False), _PHONE_CODE_CALL) is None


@pytest.mark.parametrize("placeholder", ["No Selection", "Nothing selected", "-- Select --"])
async def test_a_placeholder_sent_as_the_only_option_is_no_option_list(placeholder: str) -> None:
    """Seen live on SuccessFactors: the run sent "No Selection" as the only option of a
    "Currency" list whose options load when opened; the answer is given as free text
    (chosen by its label on the page) instead of not at all."""
    handler = _lookup_handler(page=False)
    call = {"text": "* Currency", "field_type": "select", "options": [placeholder]}
    assert await _value(handler, call) == "INR"


# Seen live on a SuccessFactors application form: these fields went unanswered although
# the resume states them. rich_bank(): "B.Tech in Computer Science, Example University"
# (2017-2021), a full-time role since 2022-07 and an internship.
def _select(text: str, options: list[str]) -> ScreeningQuestion:
    return ScreeningQuestion(text=text, field_type=FieldType.SELECT, options=options)


@pytest.mark.parametrize("text", ["Total Experience", "Overall Experience (in years)"])
async def test_a_bare_total_experience_label_gets_the_full_time_years(text: str) -> None:
    answer = await provider().answer(ScreeningQuestion(text=text))
    assert answer is not None
    assert float(str(answer.value)) == 4.0  # 2022-07 to 2026-11, the internship not counted


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (
            _select(
                "Academic/Professional Qualifications",
                ["No Selection", "Graduate", "Post Graduate", "Doctorate"],
            ),
            "Graduate",
        ),
        # Seen live: the one option starting with the level, not the one containing it.
        (
            _select(
                "Academic/Professional Qualifications",
                ["No Selection", "Post Graduate", "Graduate/University", "Diploma"],
            ),
            "Graduate/University",
        ),
        # The level first, also before the options are known (a widget list).
        (ScreeningQuestion(text="Highest Qualification"), "Graduate"),
        (_select("Qualification", ["B.Tech/B.E.", "MCA", "MBA"]), "B.Tech/B.E."),
        (_select("Degree", ["No Selection", "B.E./B.Tech", "M.Tech", "MBA"]), "B.E./B.Tech"),
        (_select("Major", ["Computer Science", "Electronics"]), "Computer Science"),
        (ScreeningQuestion(text="School/University"), "Example University"),
        (
            _select("Fresher / Experienced", ["No Selection", "Fresher", "Experienced"]),
            "Experienced",
        ),
        (
            _select("Currency", ["No Selection", "INR - Indian Rupee", "USD - US Dollar"]),
            "INR - Indian Rupee",
        ),
        (ScreeningQuestion(text="Currency"), "INR"),
        # Seen live: the model reworded the page's "Currency".
        (
            _select("Currency for Expected CTC (INR, USD, ...)", ["No Selection", "INR", "USD"]),
            "INR",
        ),
        # Seen live: a nationality list names the citizen ("Indian"), not the country.
        (_select("Nationality", ["No Selection", "American", "Indian"]), "Indian"),
        (_select("Nationality", ["India", "Indonesia"]), "India"),
        (ScreeningQuestion(text="Nationality"), "Indian"),
        (ScreeningQuestion(text="Country of Citizenship"), "India"),
    ],
)
async def test_education_level_and_currency_come_from_facts(
    question: ScreeningQuestion, expected: str
) -> None:
    answer = await provider().answer(question)
    assert answer is not None
    assert answer.value == expected


_DECLARATION = (
    "I, hereby confirm to the best of my knowledge, that all information (personal, "
    "experience, education, pre-employment, compensation related etc.) are true and "
    "correct. I also understand and agree that failure to disclose any relevant "
    "information or sharing any false information may result in serious action against "
    "me including rejection of candidature/termination of employment."
)


async def test_a_truth_declaration_is_ticked_only_when_the_member_opted_in() -> None:
    """Seen live on a SuccessFactors form; the member chose to let the engine tick
    "the information I gave is true" declarations (standing answer)."""
    box = ScreeningQuestion(text=_DECLARATION, field_type=FieldType.CHECKBOX)
    assert await provider().answer(box) is None  # not opted in: asked
    opted = provider(
        profile(standing_answers={"eeo_gender": "Prefer not to say", "truth_declaration": "Yes"})
    )
    answer = await opted.answer(box)
    assert answer is not None
    assert answer.value in {True, "Yes"}
    assert answer.source is AnswerSource.STANDING_ANSWER
    # Anything beyond "it is true" is never ticked by this answer.
    for more in (
        "I confirm the information is true and consent to a background check.",
        "I certify that the above is correct and accept the Terms and Conditions.",
        "I confirm this is accurate and waive my right to arbitration.",
    ):
        assert (
            await opted.answer(ScreeningQuestion(text=more, field_type=FieldType.CHECKBOX)) is None
        )


async def test_education_answers_never_guess() -> None:
    # Two options both say "graduate" and none is exact: ask.
    unclear = _select("Academic Qualification", ["Under Graduate", "Post Graduate"])
    assert await provider().answer(unclear) is None
    # A degree still in progress has no qualification level yet.
    bank = rich_bank()
    studying = bank.model_copy(
        update={
            "items": [
                i.model_copy(update={"end": "present"}) if i.kind is FactKind.EDUCATION else i
                for i in bank.items
            ]
        }
    )
    answers = ProfileAnswerProvider(
        profile(), QaBank("asha"), fact_bank=studying, reference_date=date(2026, 11, 29)
    )
    graduate = _select("Academic/Professional Qualifications", ["Graduate", "Post Graduate"])
    assert await answers.answer(graduate) is None
    # Internships only: a fresher.
    interns = bank.model_copy(
        update={
            "items": [i for i in bank.items if i.kind is not FactKind.ROLE or "Intern" in i.text]
        }
    )
    answers = ProfileAnswerProvider(
        profile(), QaBank("asha"), fact_bank=interns, reference_date=date(2026, 11, 29)
    )
    level = await answers.answer(_select("Fresher / Experienced", ["Fresher", "Experienced"]))
    assert level is not None
    assert level.value == "Fresher"


@pytest.mark.parametrize(
    ("text", "expected"), [("Country/Region of Citizenship", "India"), ("Nationality", "Indian")]
)
async def test_which_country_of_citizenship_is_a_country_not_yes(text: str, expected: str) -> None:
    answer = await provider().answer(ScreeningQuestion(text=text))
    assert answer is not None
    assert answer.value == expected


async def test_a_yes_no_citizenship_question_stays_yes_no() -> None:
    answer = await provider().answer(ScreeningQuestion(text="Are you a citizen of India?"))
    assert answer is not None
    assert answer.value is True or answer.value == "Yes"


async def test_a_versioned_skill_answers_for_the_skill_itself() -> None:
    """Seen live: "How many years ... with Java?" for a fact bank that says "Java 21"."""
    bank = rich_bank()
    bank = bank.model_copy(
        update={"items": [*bank.items, fact("skill-java", FactKind.SKILL, "Java 21", years=1.4)]}
    )
    answers = ProfileAnswerProvider(profile(), QaBank("asha"), fact_bank=bank)
    answer = await answers.answer(
        ScreeningQuestion(text="How many years of work experience do you have with Java?")
    )
    assert answer is not None
    assert float(str(answer.value)) == 1.4


async def test_a_zero_notice_period_picks_immediately() -> None:
    """Seen live: "0 days" fits no option of a notice-period dropdown."""
    answers = provider(profile(notice_period_days=0))
    question = ScreeningQuestion(
        text="Current notice period",
        field_type=FieldType.SELECT,
        options=["Immediately", "15 days", "30 days", "60 days", "90 days"],
    )
    answer = await answers.answer(question)
    assert answer is not None
    assert answer.value == "Immediately"


async def test_lookup_answers_a_dropdown_whose_options_were_cut_short() -> None:
    """Seen live: the AI's page snapshot cut a country list at 60 options, before
    "India"; the member's answer still comes from the profile, without the cut list."""

    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        del member_id
        return provider()

    handler = LookupAnswerHandler(providers)
    cut = [f"Country {i}" for i in range(60)]
    question = ScreeningQuestion(
        text="Country/Region of Residence", field_type=FieldType.SELECT, options=cut
    )
    result = await handler(ctx(), LookupAnswerInput(question=question))
    assert result.found
    assert result.answer is not None
    assert result.answer.value == "India"
    short = question.model_copy(update={"options": cut[:5]})
    assert not (await handler(ctx(), LookupAnswerInput(question=short))).found


async def test_a_skill_without_years_uses_the_members_default_only_when_set() -> None:
    """Seen live: every "years with <skill>" question parked when the fact bank had no
    years for that skill. The member may declare one default for such skills; without
    it the question is still asked, and a figure in the fact bank or a saved answer
    always wins over the default."""
    mongo = "How many years of work experience do you have with MongoDB?"
    assert await ask(mongo) is None  # no default declared: asked, never guessed

    standing = {"eeo_gender": "Prefer not to say", DEFAULT_SKILL_YEARS: "1"}
    with_default = provider(profile(standing_answers=standing))
    answer = await ask(mongo, p=with_default)
    assert answer is not None
    assert float(str(answer.value)) == 1.0
    assert answer.source is AnswerSource.STANDING_ANSWER

    # A saved answer for that exact question wins over the default.
    with_default.qa_bank.add(mongo, "2")
    saved = await ask(mongo, p=with_default)
    assert saved is not None
    assert str(saved.value) == "2"

    # Total experience is not a skill question: it comes from the roles, never the default.
    total = await ask("How many years of total work experience do you have?", p=with_default)
    assert total is not None
    assert total.source is AnswerSource.FACT_BANK


@pytest.mark.parametrize("bad", ["one", "-1", "99"])
async def test_a_default_that_is_not_a_sensible_number_is_ignored(bad: str) -> None:
    standing = {DEFAULT_SKILL_YEARS: bad}
    answer = await ask(
        "How many years of work experience do you have with MongoDB?",
        p=provider(profile(standing_answers=standing)),
    )
    assert answer is None


@pytest.mark.parametrize(
    ("text", "key", "expected"),
    [
        ("Current Company", None, "Example Corp"),
        ("Current Employer", None, "Example Corp"),
        ("Company", None, "Example Corp"),
        ("Job Title", None, "Software Engineer"),
        ("Current Designation", None, "Software Engineer"),
        ("Employer", "current_company", "Example Corp"),
        ("Your title", "current_title", "Software Engineer"),
        # Seen live (Ceipal): the label says which title it means in brackets.
        ("Job Title (current)", None, "Software Engineer"),
        ("Company (Present)", None, "Example Corp"),
    ],
)
async def test_current_company_and_title_come_from_the_current_role(
    text: str, key: str | None, expected: str
) -> None:
    """Seen live: "Current Company" and "Job Title" parked applications although the
    fact bank holds the current role ("Software Engineer, Example Corp", to present)."""
    data: dict[str, object] = {"text": text}
    if key:
        data["key"] = key
    answer = await provider().answer(ScreeningQuestion.model_validate(data), country="IN")
    assert answer is not None
    assert answer.value == expected
    assert answer.source is AnswerSource.FACT_BANK


async def test_no_current_role_means_the_question_is_asked() -> None:
    """Only roles that ended (and internships) in the fact bank: no current company."""
    bank = rich_bank()
    ended = [
        item.model_copy(update={"end": "2024-01"}) if item.kind is FactKind.ROLE else item
        for item in bank.items
    ]
    qa = QaBank("asha")
    p = ProfileAnswerProvider(profile(), qa, fact_bank=bank.model_copy(update={"items": ended}))
    assert await p.answer(ScreeningQuestion(text="Current Company"), country="IN") is None
    assert current_role(bank.model_copy(update={"items": ended})) is None


async def test_standing_consent_picks_the_single_consenting_option() -> None:
    """Seen live (Ceipal): "Choose one of the Consent Request for job" with the one option
    "Consent for all jobs" was left empty, so the site refused the application."""
    consenting = provider(profile(standing_answers={"gdpr_consent": "Yes"}))
    question = q(
        "Choose one of the Consent Request for job", FieldType.RADIO, ["Consent for all jobs"]
    )
    answer = await consenting.answer(question, country="IN")
    assert answer is not None
    assert answer.value == "Consent for all jobs"
    # Two options that grant consent: which one is the member's call, so it is asked.
    both = q(
        "Choose one of the Consent Request for job",
        FieldType.RADIO,
        ["Consent for this job only", "Consent for all jobs"],
    )
    assert await consenting.answer(both, country="IN") is None
    # Without a standing consent nothing is chosen.
    assert await provider().answer(question, country="IN") is None


async def test_commuting_to_a_target_city_is_yes_only_when_opted_in() -> None:
    """Seen live (LinkedIn): "This job requires commute to Gurgaon, 5 days a week" parked
    an application although Gurugram is a target city."""
    standing = {"eeo_gender": "Prefer not to say", COMMUTE_TO_TARGET_CITIES: "Yes"}
    opted = provider(profile(standing_answers=standing), target_cities=["GURUGRAM", "Pune"])
    yes_no = ["Yes", "No"]
    gurgaon = q(
        "This job requires commute to Gurgaon, 5 days a week. Comfortable?", FieldType.RADIO, yes_no
    )
    answer = await opted.answer(gurgaon, country="IN")
    assert answer is not None
    assert answer.value == "Yes"
    other_city = q(
        "Are you comfortable working from the office in Chennai?", FieldType.RADIO, yes_no
    )
    assert await opted.answer(other_city, country="IN") is None
    no_city = q("Are you comfortable commuting to the office?", FieldType.RADIO, yes_no)
    assert await opted.answer(no_city, country="IN") is None
    # Not opted in: asked, even for a target city.
    plain = provider(target_cities=["GURUGRAM"])
    assert await plain.answer(gurgaon, country="IN") is None


async def test_lookup_answers_for_the_jobs_own_country_over_the_models() -> None:
    """Seen live: a work-rights answer saved for India was missed on an India job, the
    country the model passed being another one. The engine's record of the job's
    country wins; the model's is used only when the engine has none."""
    bank = QaBank("asha")
    bank.add("Work rights", "Full", country="IN")

    async def providers(member_id: str) -> ProfileAnswerProvider | None:
        del member_id
        return ProfileAnswerProvider(profile(), bank, fact_bank=rich_bank())

    question = q("Work rights", FieldType.SELECT, ["Full", "Limited"])
    india_job = LookupAnswerHandler(providers, job_country=lambda _ctx: "IN")
    found = await india_job(ctx(), LookupAnswerInput(question=question, country="AU"))
    assert found.found
    assert found.answer is not None
    assert found.answer.value == "Full"

    unknown_country = LookupAnswerHandler(providers, job_country=lambda _ctx: None)
    asked = await unknown_country(ctx(), LookupAnswerInput(question=question, country="AU"))
    assert not asked.found  # the model said AU and the engine had no country: asked


async def test_work_rights_full_only_where_the_profile_says_authorized() -> None:
    """Seen live (Avature): "Work Rights (Country: India; Work rights: Full/Limited)"
    parked an India application although the profile answers it."""
    full_or_limited = ["Full", "Limited"]
    india = q(
        "Work Rights (Country: India; Work rights: Full/Limited)", FieldType.SELECT, full_or_limited
    )
    answer = await ask(india.text, FieldType.SELECT, full_or_limited)
    assert answer is not None
    assert answer.value == "Full"
    # The fixture profile needs sponsorship in the US: never "Full" there.
    us = await ask("Work rights in the United States", FieldType.SELECT, full_or_limited)
    assert us is None
    # No country named: the job's country decides.
    assert (await ask("Work rights", FieldType.SELECT, full_or_limited, country="IN")) is not None
    assert (await ask("Work rights", FieldType.SELECT, full_or_limited, country="US")) is None


@pytest.mark.parametrize(
    ("days", "expected"),
    [(0, "Yes"), (30, "No"), (None, None)],
)
async def test_can_you_start_immediately_follows_the_notice_period(
    days: int | None, expected: str | None
) -> None:
    """Seen live (LinkedIn): "We must fill this position urgently. Can you start
    immediately?" parked two applications although the profile's notice period says it."""
    p = provider(profile(notice_period_days=days))
    answer = await p.answer(
        q(
            "We must fill this position urgently. Can you start immediately?",
            FieldType.RADIO,
            ["Yes", "No"],
        ),
        country="IN",
    )
    assert (answer.value if answer is not None else None) == expected


@pytest.mark.parametrize(
    ("question", "days", "expected"),
    [
        ("Notice Period- 30 days", 0, "Yes"),
        ("Notice Period- 30 days", 30, "Yes"),
        ("Notice Period- 30 days", 60, "No"),
        ("Can you join within 2 weeks?", 7, "Yes"),
        ("Can you join within 2 weeks?", 30, "No"),
        # Asked: a minimum, a range, or no period named.
        ("Is your notice period more than 30 days?", 0, None),
        ("Notice period 15-30 days", 0, None),
        ("Are you serving your notice period?", 0, None),
        ("Notice Period- 30 days", None, None),
    ],
)
async def test_a_yes_no_notice_period_limit_follows_the_profile(
    question: str, days: int | None, expected: str | None
) -> None:
    """Seen live (LinkedIn): "Notice Period- 30 days" (Yes / No) parked an application
    although the profile's notice period is 0 days."""
    p = provider(profile(notice_period_days=days))
    answer = await p.answer(q(question, FieldType.RADIO, ["Yes", "No"]), country="IN")
    assert (answer.value if answer is not None else None) == expected


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Candidates applying current location should be Pune only", "Yes"),
        ("Candidates applying current location should be Chennai only", "No"),
        ("Is your current location Bengaluru?", "No"),
        # Asked: an area rather than a city, or no city named.
        ("Is your current location near Pune?", None),
        ("Current location Delhi NCR?", None),
        ("Is your current location the same as the job's?", None),
    ],
)
async def test_a_yes_no_current_location_compares_the_profile_city(
    question: str, expected: str | None
) -> None:
    """Seen live (LinkedIn): "Candidates applying current location should be Pune only"
    (Yes / No) parked an application; the profile's city answers it truthfully. The
    LinkedIn adapter keys it "city": the city itself fits no option, so it is not the
    answer (it parked the application once more)."""
    p = provider(profile())
    for keys in ({}, {"key": "city"}):
        asked = q(question, FieldType.RADIO, ["Yes", "No"], **keys)
        answer = await p.answer(asked, country="IN")
        assert (answer.value if answer is not None else None) == expected, keys


async def test_a_gender_answer_if_required_is_used_only_without_a_way_to_decline() -> None:
    """Seen live: a required Gender dropdown without "prefer not to say" parked a job.
    The member's ``eeo_gender_if_required`` answers it; a form that offers a way to
    decline still gets "prefer not to say", and so does a free-text field."""
    p = provider(profile(standing_answers={"eeo_gender_if_required": "Male"}))
    no_decline = await p.answer(q("Gender", FieldType.SELECT, ["Male", "Female"]), country="IN")
    assert no_decline is not None
    assert no_decline.value == "Male"
    offered = ["Male", "Female", "Prefer not to say"]
    with_decline = await p.answer(q("Gender", FieldType.SELECT, offered), country="IN")
    assert with_decline is not None
    assert with_decline.value == "Prefer not to say"
    free_text = await p.answer(q("Gender"), country="IN")
    assert free_text is not None
    assert free_text.value == "prefer not to say"
    # Without the member's answer, a choice with no way to decline is still asked.
    none = await provider(profile()).answer(
        q("Gender", FieldType.SELECT, ["Male", "Female"]), country="IN"
    )
    assert none is None


async def test_the_members_answer_to_the_very_question_beats_a_profile_field() -> None:
    """Seen live: "CTC range- 8-10LPA 3- 5yrs 10-16LPA- 5-8yrs" (Yes / No) matched the
    current-pay field, whose figure fits neither option; the member's saved "No" was
    never reached. Another pay question still gets the profile's figure."""
    qa = QaBank("asha")
    question = "CTC range- 8-10LPA 3- 5yrs 10-16LPA- 5-8yrs"
    qa.add(question, "No")
    p = ProfileAnswerProvider(
        profile(), qa, fact_bank=rich_bank(), reference_date=date(2026, 11, 29)
    )
    band = await p.answer(q(question, FieldType.RADIO, ["Yes", "No"]), country="IN")
    assert band is not None
    assert band.value == "No"
    assert band.source is AnswerSource.QA_BANK
    pay = await p.answer(q("Current CTC (in LPA)", FieldType.NUMBER), country="IN")
    assert pay is not None
    assert pay.source is not AnswerSource.QA_BANK


async def test_a_saved_answer_that_fits_no_option_does_not_stop_the_rules() -> None:
    """Regression (seen live): "Work rights" saved as "Full" fit no option of a form
    offering "Full work rights", and stopped the work-rights rule. A saved answer is
    used when it fits; otherwise the rules answer, and "Full" picks "Full work rights"."""
    qa = QaBank("asha")
    qa.add("Work rights", "Full")
    p = ProfileAnswerProvider(
        profile(), qa, fact_bank=rich_bank(), reference_date=date(2026, 11, 29)
    )
    options = ["Full work rights", "Limited work rights"]
    answer = await p.answer(q("Work rights", FieldType.RADIO, options), country="IN")
    assert answer is not None
    assert answer.value == "Full work rights"


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["0-1 Years", "1-2 Years", "2-5 Years", "5+ Years"], "2-5 Years"),
        (["0-1", "1-3", "3-5", "5-8"], "3-5"),
        (["Less than 1 year", "1 to 2 years", "More than 2 years"], "More than 2 years"),
    ],
)
async def test_years_of_experience_pick_the_range_that_holds_them(
    options: list[str], expected: str
) -> None:
    """Seen live: a Ceipal "Experience (years of experience)" dropdown of ranges parked
    two jobs; the member's years (about 4 here, from the fact bank's roles) fit one range,
    the lower bound inclusive ("2-5", not "1-2")."""
    answer = await provider().answer(
        q("Total years of experience", FieldType.SELECT, options), country="IN"
    )
    assert answer is not None
    assert answer.value == expected


async def test_primary_skills_come_from_the_fact_bank_most_years_first() -> None:
    """Seen live: a required "Primary Skills" parked two jobs. Free text gets the top
    skills; a single choice the strongest listed one; a multiple choice every listed
    skill the member has, and never one the fact bank lacks."""
    p = provider()
    text = await p.answer(q("Primary Skills"), country="IN")
    assert text is not None
    assert str(text.value).startswith("Python, PostgreSQL, FastAPI")
    offered = ["Java", "PostgreSQL", "Python", "React"]
    single = await p.answer(q("Primary Skills", FieldType.SELECT, offered), country="IN")
    assert single is not None
    assert single.value == "Python"
    multi = await p.answer(q("Key skills", FieldType.MULTISELECT, offered), country="IN")
    assert multi is not None
    assert multi.value == ["Python", "PostgreSQL"]
    none = await p.answer(q("Primary Skills", FieldType.SELECT, ["Java", "React"]), country="IN")
    assert none is None
