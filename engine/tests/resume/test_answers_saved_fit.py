"""Saved answers fitted to the form's options, and labels the profile answers: a saved
number against "N months" options, a saved list against a "select all that apply"
question, "current or most recent employer", "Preferred First Name", and the saved answer
reported when it fits no option. All data is made up."""

from __future__ import annotations

from datetime import date

from snoozehire.contracts.resume import (
    ContactInfo,
    FieldType,
    Profile,
    ScreeningQuestion,
)
from snoozehire.profile import ProfileAnswerProvider, QaBank
from snoozehire.profile.answers import contact_key, fit_answer

from .conftest import rich_bank

MEMBER = "asha"


def _provider(bank: QaBank | None = None) -> ProfileAnswerProvider:
    profile = Profile(
        member_id=MEMBER,
        version=1,
        contact=ContactInfo(
            full_name="Asha Test", email="asha.test@example.com", city="Pune", country="IN"
        ),
    )
    return ProfileAnswerProvider(
        profile,
        bank if bank is not None else QaBank(MEMBER),
        fact_bank=rich_bank(),
        reference_date=date(2026, 12, 1),
    )


def test_a_saved_number_picks_the_option_naming_that_number() -> None:
    months = ScreeningQuestion(
        text="Please select your total additional months of experience:",
        field_type=FieldType.SELECT,
        options=["Select an option", "1 month", "3 months", "5 months", "8 months"],
    )
    assert fit_answer("5", months) == "5 months"
    assert fit_answer(5.0, months) == "5 months"
    # A comparing option is fitted by range only: 5 is not "Less than 5".
    compared = months.model_copy(update={"options": ["Less than 5", "5 to 10", "More than 10"]})
    assert fit_answer("5", compared) == "5 to 10"
    # Two options naming the number (5 months, 5 years): asked.
    both = months.model_copy(update={"options": ["5 months", "5 years"]})
    assert fit_answer("5", both) is None


def test_a_saved_list_picks_each_listed_option_it_names() -> None:
    areas = ScreeningQuestion(
        text="Which industries have you worked in?",
        field_type=FieldType.MULTISELECT,
        options=["Telecom", "Fintech", "Healthcare"],
    )
    assert fit_answer("Telecom, Fintech", areas) == ["Telecom", "Fintech"]
    partly = areas.model_copy(update={"options": ["Fintech", "Retail"]})
    assert fit_answer("Telecom, Fintech", partly) == ["Fintech"]
    none = areas.model_copy(update={"options": ["Retail", "Gaming"]})
    assert fit_answer("Telecom, Fintech", none) is None
    # A number against a year-range checkbox group (seen live on Greenhouse).
    years = ScreeningQuestion(
        text="How many years of experience you have in total?",
        field_type=FieldType.MULTISELECT,
        options=["0-4 years", "5-8 years", "9+ years"],
    )
    assert fit_answer(4.0, years) == ["0-4 years"]


async def test_current_or_most_recent_employer_is_the_current_role() -> None:
    for text in (
        "Who is your current or most recent employer?",
        "Most recent employer",
        "Current Company",
    ):
        answer = await _provider().answer(ScreeningQuestion(text=text))
        assert answer is not None, text
        assert answer.value == "Example Corp"


async def test_preferred_first_name_is_the_first_name() -> None:
    assert contact_key("Preferred First Name") == "preferred_name"
    answer = await _provider().answer(ScreeningQuestion(text="Preferred First Name"))
    assert answer is not None
    assert answer.value == "Asha"


def test_unmatched_reports_a_saved_answer_that_fits_no_option() -> None:
    bank = QaBank(MEMBER)
    bank.add("What other areas have you previous employment experience in?", "Telecom, Fintech")
    bank.add("What is your current CTC?", "12 LPA")
    provider = _provider(bank)
    asked = ScreeningQuestion(
        text="What other areas have you previous employment experience in?",
        field_type=FieldType.RADIO,
        options=["AI/ML Architect", "Database", "Mobile"],
    )
    assert provider.unmatched(asked) == "Telecom, Fintech"
    fits = asked.model_copy(update={"options": ["Telecom, Fintech", "Other"]})
    assert provider.unmatched(fits) is None
    # A sensitive answer is never repeated in a park.
    pay = ScreeningQuestion(
        text="What is your current CTC?", field_type=FieldType.SELECT, options=["0-5", "5-10"]
    )
    assert provider.unmatched(pay) is None
