"""Questions asked in a site's own wording: contact labels, "worked here before?" and a
minimum age, answered from the profile and fact bank (seen live: jobs parked on them)."""

from __future__ import annotations

import pytest

from snoozehire.contracts.resume import FieldType, ScreeningQuestion
from snoozehire.profile.answers import contact_key, minimum_age_answer, worked_there_answer

from .conftest import rich_bank


def _yn(text: str) -> ScreeningQuestion:
    return ScreeningQuestion(text=text, field_type=FieldType.RADIO, options=["Yes", "No"])


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("Given Name(s)", "first_name"),
        ("First Name *", "first_name"),
        ("Family Name", "last_name"),
        ("Surname", "last_name"),
        ("Phone Number", "phone"),
        ("Primary Phone", "phone"),
        ("Mobile No.", "phone"),
        ("Full name", "full_name"),
        ("Email address", "email"),
        ("LinkedIn URL", "linkedin_url"),
        ("LinkedIn Profile", "linkedin_url"),
        ("GitHub link", "github_url"),
        ("Portfolio URL", "portfolio_url"),
    ],
)
def test_contact_labels_map_to_contact_fields(label: str, key: str) -> None:
    assert contact_key(label) == key


@pytest.mark.parametrize(
    "label", ["Emergency contact phone", "Manager's name", "Reference phone number", "Company name"]
)
def test_other_peoples_details_are_not_the_members(label: str) -> None:
    assert contact_key(label) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Have you previously been employed or hired by Example Corp or any of its subsidiaries?",
            True,
        ),
        ("Have you already worked in Globex?", False),
        ("Are you a former Initech employee?", False),
        ("Have you ever worked for Example Corporation?", True),
    ],
)
def test_worked_there_follows_the_fact_bank_roles(text: str, expected: bool) -> None:
    assert worked_there_answer(_yn(text), rich_bank()) is expected


def test_worked_there_needs_roles() -> None:
    assert worked_there_answer(_yn("Have you worked at Globex?"), None) is None


@pytest.mark.parametrize(
    "text",
    [
        "Are you at least 16 years of age?",
        "Are you 18 years or older?",
        "Are you over 18 years old?",
    ],
)
def test_an_adult_member_is_of_age(text: str) -> None:
    assert minimum_age_answer(_yn(text), rich_bank()) is True


def test_age_questions_beyond_21_or_unrelated_are_not_answered() -> None:
    assert minimum_age_answer(_yn("Are you at least 25 years of age?"), rich_bank()) is None
    assert minimum_age_answer(_yn("Do you have at least 3 years of Java?"), rich_bank()) is None
