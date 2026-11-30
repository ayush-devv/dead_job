"""The setup wizard's profile and standing-answers step (ON3, ON4, ON9, ON11, BF13).

A member records contact details, work authorization per country, notice period, pay,
relocation, years per skill and the EEO answers in the console. Each edit is a new
profile version; the screener's BF13 filter and the answer provider read the result.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from snoozehire.contracts.config import LocationConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    Location,
    SalaryInterval,
    ScreenCode,
)
from snoozehire.contracts.resume import (
    Answer,
    AnswerSource,
    ContactInfo,
    FactBank,
    FieldType,
    Profile,
    ScreeningQuestion,
)
from snoozehire.profile import EEO_DEFAULT, ProfileAnswerProvider, QaBank
from snoozehire.screening import Screener
from tests.console.conftest import Env, csrf_of, make_posting

FULL_FORM: dict[str, str] = {
    "contact.full_name": "Asha Test",
    "contact.email": "asha.test@example.com",
    "contact.phone": "+1-555-0100",
    "contact.city": "Pune",
    "contact.country": "IN",
    "link.linkedin": "https://www.linkedin.com/in/asha-test-example",
    "link.github": "",
    "link.portfolio": "https://example.com/asha-test",
    "wa-0-country": "IN",
    "wa-0-status": "citizen",
    "wa-1-country": "us",
    "wa-1-status": "needs_sponsorship",
    "wa-2-country": "",
    "wa-2-status": "",
    "notice_period_days": "30",
    "current_pay.amount": "1,800,000",
    "current_pay.currency": "inr",
    "current_pay.interval": "year",
    "expected_pay.amount": "2400000",
    "expected_pay.currency": "INR",
    "expected_pay.interval": "year",
    "willing_to_relocate": "on",
    "preferred_cities": "Pune, Hyderabad",
    "answer.eeo_default": EEO_DEFAULT,
    "answer.eeo_gender": "Woman",
    "answer.eeo_race": "",
    "answer.eeo_ethnicity": "",
    "answer.eeo_veteran": "",
    "answer.eeo_disability": "",
    "answer.eeo_orientation": "",
    "answer.gdpr_consent": "Yes",
    "skill-skill-python": "5",
    "skill-skill-fastapi": "2.5",
    "skill-skill-postgres": "",
}


def _seed(env: Env, contact: ContactInfo, bank: FactBank | None = None) -> None:
    """What a resume upload leaves behind: a contact-only profile and the fact bank."""

    async def seed() -> None:
        await env.profiles.save(Profile(member_id="asha", version=1, contact=contact))
        if bank is not None:
            await env.fact_banks.save(bank)

    asyncio.run(seed())


def _latest(env: Env, member_id: str = "asha") -> Profile | None:
    return asyncio.run(env.profiles.latest(member_id))


def _post(laptop: TestClient, data: dict[str, str]) -> tuple[int, str, str | None]:
    token = csrf_of(laptop, "/setup/profile")
    response = laptop.post("/setup/profile", data={"csrf_token": token, **data})
    return response.status_code, response.text, response.headers.get("location")


def _posting(country: str = "IN", city: str = "Pune") -> JobPosting:
    posting = make_posting("Backend Engineer II", "Acme Careers Testbed", job_id="tb-1")
    return posting.model_copy(
        update={
            "locations": [Location(raw=f"{city}, {country}", city=city, country=country)],
            "description": "We need Python and FastAPI. 2+ years.",
        }
    )


def test_profile_step_is_required_and_asks_for_each_target_country(
    laptop: TestClient, env: Env
) -> None:
    index = laptop.get("/setup").text
    assert 'class="todo"><a href="/setup/profile"' in index
    page = laptop.get("/setup/profile").text
    assert 'name="wa-0-country" maxlength="2" value="IN"' in page
    assert "Jobs in IN are skipped until you record your work authorization" in page
    assert "Not answered" in page
    assert f'placeholder="{EEO_DEFAULT}"' in page


def test_profile_step_saves_a_new_version_with_every_answer(
    laptop: TestClient, env: Env, asha_contact: ContactInfo, asha_fact_bank: FactBank
) -> None:
    _seed(
        env,
        asha_contact.model_copy(update={"links": {"gitlab": "https://gitlab.com/x"}}),
        asha_fact_bank,
    )
    page = laptop.get("/setup/profile").text
    assert 'value="Asha Test"' in page
    assert 'name="skill-skill-python" min="0" max="60" step="any" value="4"' in page

    status, _, location = _post(laptop, FULL_FORM)

    assert status == 303
    assert location == "/setup/salary"
    profile = _latest(env)
    assert profile is not None
    assert profile.version == 2
    auth = {w.country: w for w in profile.work_authorization}
    assert set(auth) == {"IN", "US"}
    assert (auth["IN"].citizen, auth["IN"].authorized, auth["IN"].needs_sponsorship) == (
        True,
        True,
        False,
    )
    assert (auth["US"].authorized, auth["US"].needs_sponsorship) == (False, True)
    assert profile.notice_period_days == 30
    assert profile.current_pay is not None
    assert profile.current_pay.min_amount == 1_800_000
    assert profile.current_pay.currency == "INR"
    assert profile.current_pay.interval is SalaryInterval.YEAR
    assert profile.expected_pay is not None
    assert profile.expected_pay.min_amount == 2_400_000
    assert profile.willing_to_relocate
    assert profile.preferred_cities == ["Pune", "Hyderabad"]
    assert profile.standing_answers == {
        "eeo_default": EEO_DEFAULT,
        "eeo_gender": "Woman",
        "gdpr_consent": "Yes",
    }
    assert profile.contact.links == {
        "gitlab": "https://gitlab.com/x",  # links the form does not show are kept
        "linkedin": "https://www.linkedin.com/in/asha-test-example",
        "portfolio": "https://example.com/asha-test",
    }
    # ON11: the earlier version is kept; years per skill are a new fact-bank version.
    first = asyncio.run(env.profiles.get("asha", 1))
    assert first is not None
    assert first.work_authorization == []
    bank = asyncio.run(env.fact_banks.latest("asha"))
    assert bank is not None
    assert bank.version == 2
    years = {i.id: i.years for i in bank.items if i.kind.value == "skill"}
    assert years == {"skill-python": 5.0, "skill-fastapi": 2.5, "skill-postgres": None}
    assert [i.id for i in bank.items] == [i.id for i in asha_fact_bank.items]  # none added
    # Only field names are audited, never values (SEC1, PV).
    event = next(e for e in env.audit.events if e.action == "console.setup.profile")
    fields = event.details["fields"]
    assert isinstance(fields, list)
    assert {"work_authorization", "current_pay", "standing_answers"} <= set(map(str, fields))
    assert "fact_bank.skill_years" in fields
    dumped = event.model_dump_json()
    for value in ("1800000", "Woman", "citizen", "needs_sponsorship", "linkedin.com"):
        assert value not in dumped
    assert 'class="done"><a href="/setup/profile"' in laptop.get("/setup").text
    assert "Jobs in IN are skipped" not in laptop.get("/setup/profile").text


def test_saving_the_same_answers_again_adds_no_version(
    laptop: TestClient, env: Env, asha_contact: ContactInfo
) -> None:
    _seed(env, asha_contact)
    form = {k: v for k, v in FULL_FORM.items() if not k.startswith("skill-")}
    assert _post(laptop, form)[0] == 303
    assert _post(laptop, form)[0] == 303
    profile = _latest(env)
    assert profile is not None
    assert profile.version == 2
    assert "Nothing changed in your profile" in laptop.get("/setup/profile").text
    changed = {**form, "notice_period_days": "60"}
    assert _post(laptop, changed)[0] == 303
    latest = _latest(env)
    assert latest is not None
    assert (latest.version, latest.notice_period_days) == (3, 60)


def test_a_member_without_a_resume_can_create_a_profile(laptop: TestClient, env: Env) -> None:
    assert _latest(env) is None
    data = {
        "contact.full_name": "Asha Test",
        "contact.email": "asha.test@example.com",
        "wa-0-country": "IN",
        "wa-0-status": "authorized",
    }
    status, _, _ = _post(laptop, data)
    assert status == 303
    profile = _latest(env)
    assert profile is not None
    assert profile.version == 1
    assert profile.authorization_for("IN") is not None
    assert profile.standing_answers == {}  # empty EEO answers: the default applies
    assert _latest(env, "bo") is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"wa-1-country": "India"}, "is not a two-letter country code"),
        ({"wa-1-country": "IN"}, "Work authorization for IN is listed twice"),
        ({"wa-2-status": "citizen"}, "Choose the country for each work authorization"),
        ({"wa-0-status": "maybe"}, "choose one of the listed answers"),
        ({"current_pay.currency": ""}, "Current pay: give the three-letter currency"),
        ({"expected_pay.amount": "lots"}, "Expected pay: the amount must be a number"),
        ({"notice_period_days": "-3"}, "Notice period: a whole number of days"),
        ({"skill-skill-python": "many"}, "Years with Python: enter a number"),
        ({"skill-skill-python": "99"}, "must be between 0 and 60"),
        ({"contact.full_name": ""}, "Enter your full name."),
        ({"contact.email": "not-an-email"}, "Enter a valid email address."),
        ({"contact.country": "India"}, "Your country is a two-letter code"),
        ({"link.portfolio": "javascript:alert(1)"}, "enter a web address"),
        ({"answer.gdpr_consent": "Sure"}, "Data-processing consent"),
    ],
)
def test_bad_input_is_reported_and_nothing_is_saved(
    laptop: TestClient,
    env: Env,
    asha_contact: ContactInfo,
    asha_fact_bank: FactBank,
    changes: dict[str, str],
    message: str,
) -> None:
    _seed(env, asha_contact, asha_fact_bank)
    status, text, _ = _post(laptop, {**FULL_FORM, **changes})
    assert status == 422
    assert message in text
    profile = _latest(env)
    assert profile is not None
    assert profile.version == 1
    bank = asyncio.run(env.fact_banks.latest("asha"))
    assert bank is not None
    assert bank.version == 1
    # The member's input is shown again, so nothing they typed is lost.
    assert 'value="Pune, Hyderabad"' in text
    assert "console.setup.profile" not in env.actions()


def test_years_never_add_a_skill(
    laptop: TestClient, env: Env, asha_contact: ContactInfo, asha_fact_bank: FactBank
) -> None:
    _seed(env, asha_contact, asha_fact_bank)
    form = {
        **{k: v for k, v in FULL_FORM.items() if not k.startswith("skill-")},
        "skill-skill-rust": "3",
    }
    assert _post(laptop, form)[0] == 303
    bank = asyncio.run(env.fact_banks.latest("asha"))
    assert bank is not None
    assert bank.version == 1  # no skill's years changed: no new fact-bank version
    assert bank.get("skill-rust") is None


def test_profile_step_needs_csrf(laptop: TestClient, env: Env) -> None:
    response = laptop.post("/setup/profile", data=FULL_FORM)
    assert response.status_code == 403
    assert _latest(env) is None


def test_settings_links_to_the_profile(laptop: TestClient) -> None:
    page = laptop.get("/settings").text
    assert 'href="/setup/profile"' in page
    assert "Edit your profile" in page


def test_a_member_set_up_in_the_console_passes_the_bf13_filter(
    laptop: TestClient, env: Env, asha_config: SnoozeHireConfig, asha_contact: ContactInfo
) -> None:
    """The contact-only profile a resume upload leaves fails every job in a known
    country; after the profile step the same job passes the work-authorization rule."""
    _seed(env, asha_contact)
    before = Screener(asha_config, profile=_latest(env)).screen(_posting())
    assert not before.eligible
    assert ScreenCode.WORK_AUTHORIZATION in {r.code for r in before.reasons}

    status, _, _ = _post(laptop, FULL_FORM)
    assert status == 303

    after = Screener(asha_config, profile=_latest(env)).screen(_posting())
    assert after.eligible, after.reasons
    assert after.outcome is LifecycleState.SCREENED_ELIGIBLE
    assert "authorized to work in IN" in after.reasons[0].detail
    # Needs sponsorship in the US: a JD that will not sponsor is still skipped (BF13).
    us = asha_config.model_copy(update={"locations": LocationConfig(countries=["US"])})
    no_visa = _posting("US", "Austin").model_copy(
        update={"description": "Python and FastAPI. We do not offer visa sponsorship."}
    )
    skipped = Screener(us, profile=_latest(env)).screen(no_visa)
    assert ScreenCode.WORK_AUTHORIZATION in {r.code for r in skipped.reasons}


def test_the_answer_provider_uses_the_console_answers(
    laptop: TestClient, env: Env, asha_contact: ContactInfo, asha_fact_bank: FactBank
) -> None:
    _seed(env, asha_contact, asha_fact_bank)
    assert _post(laptop, FULL_FORM)[0] == 303
    profile = _latest(env)
    bank = asyncio.run(env.fact_banks.latest("asha"))
    assert profile is not None
    provider = ProfileAnswerProvider(profile, QaBank("asha"), fact_bank=bank)

    def ask(
        text: str, country: str, kind: FieldType = FieldType.TEXT, options: list[str] | None = None
    ) -> Answer | None:
        question = ScreeningQuestion(text=text, field_type=kind, options=options or [])
        return asyncio.run(provider.answer(question, country=country))

    sponsorship = ask("Will you require visa sponsorship?", "US", FieldType.RADIO, ["Yes", "No"])
    assert sponsorship is not None
    assert sponsorship.value == "Yes"
    gender = ask("What is your gender?", "US")
    assert gender is not None
    assert (gender.value, gender.source) == ("Woman", AnswerSource.STANDING_ANSWER)
    veteran = ask("Are you a protected veteran?", "US")
    assert veteran is not None
    assert veteran.value == EEO_DEFAULT
    notice = ask("What is your notice period in days?", "IN", FieldType.NUMBER)
    assert notice is not None
    assert notice.value == 30.0
    python = ask("How many years of experience do you have with Python?", "IN", FieldType.NUMBER)
    assert python is not None
    assert python.value == 5.0
