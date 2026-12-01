"""Housekeeping answers derived from facts (profile/derived.py): country, phone country
code, a mobile number's type, and how the member heard about the job. The option lists
are the shapes a live Phenom portal served (1 December 2026), with a placeholder name."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from snoozehire.contracts.jobs import JobPosting, SourceKind, SourceRef
from snoozehire.contracts.resume import ContactInfo, FieldType, ScreeningQuestion
from snoozehire.profile.derived import contact_answer, found_on, source_answer

HEARD_OPTIONS = [
    "Please Select",
    "NBMBAA, Prospanica, Afrotech",
    "Other",
    "Career Fair/University Event",
    "Referred by Globex Employee",
    "Globex Career Site",
    "Facebook, Twitter, Instagram, Youtube",
    "Glassdoor",
    "Handshake",
    "Indeed",
    "LinkedIn",
    "Monster",
    "Naukri",
    "EY Career Page",
]
CODE_OPTIONS = ["Please Select", "Hungary (+36)", "India (+91)", "Indonesia (+62)", "Iran (+98)"]

# A synthetic Indian mobile (India reserves no fictional range): repeated digits, built at
# runtime so the repository privacy scan never sees a plausible subscriber number.
MOBILE = "9" * 5 + "0" * 5
INDIA = ContactInfo(
    full_name="Asha Test", email="asha.test@example.com", phone=MOBILE, country="IN"
)


def _select(text: str, options: list[str]) -> ScreeningQuestion:
    return ScreeningQuestion(text=text, field_type=FieldType.SELECT, options=options)


def test_country_and_phone_code_come_from_the_contact_country() -> None:
    assert contact_answer(_select("Country Phone Code*", CODE_OPTIONS), INDIA) == "India (+91)"
    assert contact_answer(_select("Country*", ["Please Select", "India", "Indonesia"]), INDIA) == (
        "India"
    )
    assert contact_answer(ScreeningQuestion(text="Country of residence"), INDIA) == "India"
    # Not a residence question: citizenship and work authorisation are answered elsewhere.
    for text in ("Country of citizenship", "Are you authorized to work in this country?"):
        assert contact_answer(_select(text, ["India", "Other"]), INDIA) is None
    nowhere = INDIA.model_copy(update={"country": None})
    assert contact_answer(_select("Country*", ["India"]), nowhere) is None


def test_a_phone_type_only_for_a_known_mobile_number() -> None:
    question = _select("Device Type*", ["Please Select", "Home", "Mobile", "Work"])
    assert contact_answer(question, INDIA) == "Mobile"
    landline = INDIA.model_copy(update={"phone": "02012345678"})
    assert contact_answer(question, landline) is None  # asked once instead
    abroad = INDIA.model_copy(update={"country": "US", "phone": "4155550123"})
    assert contact_answer(question, abroad) is None


def test_an_ambiguous_option_is_never_picked() -> None:
    two = _select("Country Phone Code", ["India (+91)", "+91 India"])
    assert contact_answer(two, INDIA) is None


def _posting(*refs: SourceRef) -> JobPosting:
    return JobPosting(title="SDE", company="Globex", source_refs=list(refs))


NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("ref", "where"),
    [
        (SourceRef(source=SourceKind.LINKEDIN_SEARCH, source_job_id="1"), "LinkedIn"),
        (SourceRef(source=SourceKind.JOB_ALERT_EMAIL, source_job_id="1"), "LinkedIn"),
        (SourceRef(source=SourceKind.ATS_BOARD_API, source_job_id="1"), "company website"),
        (
            SourceRef(source=SourceKind.JOBSPY, source_job_id="1", url="https://in.indeed.com/x"),
            "Indeed",
        ),
        (SourceRef(source=SourceKind.JOBSPY, source_job_id="1", url="https://example.com"), None),
        (SourceRef(source=SourceKind.MANUAL_URL, source_job_id="1"), None),
    ],
)
def test_where_the_engine_found_a_job(ref: SourceRef, where: str | None) -> None:
    assert found_on(_posting(ref)) == where


def test_the_first_sighting_is_where_the_member_heard_of_it() -> None:
    later = SourceRef(source=SourceKind.ATS_BOARD_API, source_job_id="2", seen_at=NOW)
    first = SourceRef(
        source=SourceKind.LINKEDIN_SEARCH, source_job_id="1", seen_at=NOW - timedelta(days=1)
    )
    assert found_on(_posting(later, first)) == "LinkedIn"


def test_how_did_you_hear_is_answered_with_where_the_job_was_found() -> None:
    heard = _select("How did you hear about us?*", HEARD_OPTIONS)
    assert source_answer(heard, "LinkedIn") == "LinkedIn"
    assert source_answer(heard, "company website") == "Globex Career Site"
    assert source_answer(heard, None) is None
    assert source_answer(ScreeningQuestion(text="How did you find this job?"), "Indeed") == (
        "Indeed"
    )
    # A referral question is not "where": never answered from the source.
    referral = _select("Were you referred by an employee? Referral source", ["Yes", "No"])
    assert source_answer(referral, "LinkedIn") is None
    assert source_answer(_select("Expected salary", ["10", "20"]), "LinkedIn") is None
