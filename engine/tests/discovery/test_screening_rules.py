"""Individual screening rules: language, salary, skills, roles, authorization, words."""

from __future__ import annotations

import pytest

from snoozehire.contracts.config import RoleFamily
from snoozehire.contracts.jobs import Salary, SalaryInterval, SalarySource
from snoozehire.contracts.resume import Level, Profile, WorkAuthorization
from snoozehire.screening.authorization import (
    check_work_authorization,
    read_authorization_signals,
)
from snoozehire.screening.language import (
    detect_language,
    missing_languages,
    spoken_language_demands,
)
from snoozehire.screening.roles import infer_level, role_family, years_required
from snoozehire.screening.rules import (
    blocklisted,
    clearance_required,
    find_bad_word,
    scam_signal,
    title_excluded,
)
from snoozehire.screening.salary import check_pay_floor, parse_salary
from snoozehire.screening.skills import SkillVocabulary, stack_match

ENGLISH_JD = (
    "We are looking for a backend engineer to design, build and operate reliable services. "
    "You will work closely with product and design, review code, and mentor others. "
    "Experience with Python and PostgreSQL is important for this role."
)
GERMAN_JD = (
    "Wir suchen eine erfahrene Softwareentwicklerin oder einen erfahrenen Softwareentwickler "
    "für unser Team in Berlin. Sie entwickeln und betreiben zuverlässige Dienste und arbeiten "
    "eng mit Produkt und Design zusammen. Gute Kenntnisse in Python sind wichtig."
)


# --------------------------------------------------------------------------- LOC7


def test_detect_language_is_deterministic() -> None:
    first = detect_language(GERMAN_JD)
    assert first is not None
    assert first.code == "de"
    assert detect_language(GERMAN_JD) == first
    english = detect_language(ENGLISH_JD)
    assert english is not None
    assert english.code == "en"


def test_short_text_is_not_judged() -> None:
    assert detect_language("Backend Engineer") is None


@pytest.mark.parametrize(
    ("text", "codes"),
    [
        ("Fluent German is required.", {"de"}),
        ("You must speak French (C1).", {"fr"}),
        ("Japanese speaker preferred, a plus.", set[str]()),
        ("Native-level Spanish and English.", {"es", "en"}),
        ("We use Go and Rust.", set[str]()),
    ],
)
def test_spoken_language_demands(text: str, codes: set[str]) -> None:
    assert spoken_language_demands(text) == codes


def test_missing_languages() -> None:
    assert missing_languages({"de", "en"}, ["en"]) == ["de"]
    assert missing_languages(set(), ["en"]) == []


# --------------------------------------------------------------------------- BF17


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Salary: $120,000 - $150,000 a year", (120_000, 150_000, "USD", SalaryInterval.YEAR)),
        ("CTC 25-35 LPA", (2_500_000, 3_500_000, "INR", SalaryInterval.YEAR)),
        ("INR 18,00,000 per annum", (1_800_000, 1_800_000, "INR", SalaryInterval.YEAR)),
        ("EUR 60k-75k base", (60_000, 75_000, "EUR", SalaryInterval.YEAR)),
        ("$60/hr contract", (60, 60, "USD", SalaryInterval.HOUR)),
        ("Pay $8,000 per month", (8_000, 8_000, "USD", SalaryInterval.MONTH)),
        ("Compensation: ₹20 lakhs", (2_000_000, 2_000_000, "INR", SalaryInterval.YEAR)),
        ("Package: 1.2 Cr", (12_000_000, 12_000_000, "INR", SalaryInterval.YEAR)),
    ],
)
def test_parse_salary(text: str, expected: tuple[float, float, str, SalaryInterval]) -> None:
    salary = parse_salary(text)
    assert salary is not None
    assert (salary.min_amount, salary.max_amount, salary.currency, salary.interval) == expected
    assert salary.source is SalarySource.DESCRIPTION


@pytest.mark.parametrize(
    "text", ["We raised $5M funding", "3+ years experience", "Salary competitive", "$120k"]
)
def test_parse_salary_ignores_non_pay_numbers(text: str) -> None:
    assert parse_salary(text) is None


def test_dollar_follows_the_posting_country() -> None:
    salary = parse_salary("Salary $95,000 - $110,000 per year", country="CA")
    assert salary is not None
    assert salary.currency == "CAD"


def test_pay_floor() -> None:
    floor = Salary(min_amount=2_000_000, currency="INR")
    low = Salary(min_amount=1_000_000, max_amount=1_500_000, currency="INR")
    high = Salary(
        min_amount=100_000, max_amount=200_000, currency="INR", interval=SalaryInterval.MONTH
    )
    assert not check_pay_floor(low, floor).ok
    assert check_pay_floor(high, floor).ok  # 2.4M/year annualised
    assert check_pay_floor(None, floor).ok
    assert check_pay_floor(low, None).ok
    other = check_pay_floor(Salary(min_amount=50_000, currency="USD"), floor)
    assert other.ok
    assert not other.compared


# --------------------------------------------------------------------------- BF15


def test_vocabulary_canonical_names() -> None:
    vocab = SkillVocabulary.default()
    assert vocab.canonical("Postgres") == "postgresql"
    assert vocab.canonical("K8s") == "kubernetes"
    assert vocab.canonical("Unheard Of") == "unheard of"


def test_extract_respects_case_sensitive_terms() -> None:
    vocab = SkillVocabulary.default()
    assert "go" in vocab.extract("We write services in Go and Python.")
    assert "go" not in vocab.extract("Ready to go the extra mile?")
    assert vocab.extract("C++ and C# experts") == ["c++", "c#"]
    assert "rest" not in vocab.extract("the rest of the team")


def test_requirements_split_by_sections() -> None:
    vocab = SkillVocabulary.default()
    jd = "Requirements:\n- Python, FastAPI\nNice to have:\n- Kafka, Kubernetes\nAWS is a plus."
    found = vocab.requirements(jd)
    assert found.required == ("python", "fastapi")
    assert found.nice_to_have == ("kafka", "kubernetes", "aws")


def test_stack_match_weights() -> None:
    match = stack_match(["python", "java"], ["kafka"], ["Python", "Kafka"])
    # (1.0 + 0.5) / (1.0 + 1.0 + 0.5)
    assert match.score == pytest.approx(0.6)
    assert match.missing == ("java",)
    assert stack_match([], [], ["python"]).score is None
    assert "tech match" in match.detail


# --------------------------------------------------------------------------- A4 roles


@pytest.mark.parametrize(
    ("title", "family"),
    [
        ("Backend Engineer II", RoleFamily.BACKEND),
        ("Senior Software Engineer", RoleFamily.GENERAL),
        ("SDE 2", RoleFamily.GENERAL),
        ("Full Stack Developer", RoleFamily.FULL_STACK),
        ("iOS Engineer", RoleFamily.MOBILE),
        ("Machine Learning Engineer", RoleFamily.ML),
        ("Site Reliability Engineer", RoleFamily.INFRA),
        ("Data Engineer", RoleFamily.DATA),
        ("Frontend Developer (React)", RoleFamily.FRONTEND),
        ("Software Engineer, Sales Platform", RoleFamily.GENERAL),
    ],
)
def test_role_family(title: str, family: RoleFamily) -> None:
    assert role_family(title).family is family


@pytest.mark.parametrize(
    "title",
    [
        "Sales Manager",
        "Technical Recruiter",
        "Engineering Manager",
        "Sales Engineer",
        "Product Manager",
        "Data Analyst",
        "Customer Support Engineer",
        "Office Assistant",
    ],
)
def test_not_sde_roles(title: str) -> None:
    assert role_family(title).family is None


@pytest.mark.parametrize(
    ("title", "seniority", "level"),
    [
        ("Software Engineer Intern", None, Level.INTERN),
        ("Graduate Engineer Trainee", None, Level.NEW_GRAD),
        ("SDE II", None, Level.SDE_2),
        ("Software Engineer 3", None, Level.SDE_3),
        ("Sr. Backend Engineer", None, Level.SENIOR),
        # Seen live: a consulting grade in the title is a senior role.
        ("Software Engineer - Manager", None, Level.SENIOR),
        ("Staff Engineer", None, Level.STAFF),
        ("Principal Engineer", None, Level.PRINCIPAL),
        ("Member of Technical Staff", None, None),
        ("Software Engineer", "Entry level", Level.SDE_1),
        ("Software Engineer", "Mid-Senior level", None),
        ("Software Engineer", None, None),
    ],
)
def test_infer_level(title: str, seniority: str | None, level: Level | None) -> None:
    assert infer_level(title, seniority) is level


@pytest.mark.parametrize(
    ("text", "years"),
    [
        ("2+ years of experience in Python", 2.0),
        ("Minimum 5 yrs in backend development", 5.0),
        ("3-5 years of professional experience", 3.0),
        ("5+ years overall experience, 2+ years with Kafka experience", 5.0),
        ("At least 4 years building services", 4.0),
        ("Founded 20 years ago, we build tools", None),
        ("We celebrate 10 years in business", None),
        ("No years mentioned", None),
        # Seen live: the company's boast set the bar and skipped a 2.5-5 year job.
        (
            "With 30 years of quarterly profitability, we look for candidates with "
            "2.5-5 years of relevant experience",
            2.5,
        ),
        ("5+ years of experience serving enterprise customers", 5.0),
    ],
)
def test_years_required(text: str, years: float | None) -> None:
    found = years_required(text)
    assert (found.min_years if found else None) == years


# --------------------------------------------------------------------------- BF13


def _profile(*auths: WorkAuthorization) -> Profile:
    return Profile.model_validate(
        {
            "member_id": "asha",
            "version": 1,
            "contact": {"full_name": "Asha Test", "email": "asha.test@example.com"},
            "work_authorization": [a.model_dump() for a in auths],
        }
    )


INDIA = WorkAuthorization(country="IN", needs_sponsorship=False, authorized=True, citizen=True)
US_SPONSOR = WorkAuthorization(country="US", needs_sponsorship=True, authorized=False)


def test_authorized_country_passes() -> None:
    assert check_work_authorization(["IN"], _profile(INDIA), "").ok


def test_unrecorded_country_is_skipped() -> None:
    result = check_work_authorization(["GB"], _profile(INDIA), "")
    assert not result.ok
    assert "no work authorization recorded for GB" in result.detail


def test_sponsorship_needed_requires_an_offer() -> None:
    profile = _profile(INDIA, US_SPONSOR)
    assert not check_work_authorization(["US"], profile, "Great team.").ok
    assert not check_work_authorization(["US"], profile, "We cannot sponsor visas.").ok
    assert check_work_authorization(["US"], profile, "Visa sponsorship is available.").ok


def test_citizenship_demand() -> None:
    permanent = WorkAuthorization(country="US", needs_sponsorship=False, authorized=True)
    profile = _profile(permanent)
    assert check_work_authorization(["US"], profile, "Hybrid role.").ok
    assert not check_work_authorization(["US"], profile, "Must be a U.S. citizen.").ok


def test_any_country_may_pass() -> None:
    assert check_work_authorization(["US", "IN"], _profile(INDIA, US_SPONSOR), "").ok


def test_unknown_country_or_profile_is_not_judged() -> None:
    assert check_work_authorization([], _profile(INDIA), "").ok
    assert check_work_authorization(["US"], None, "").ok


def test_signals_no_sponsorship_wins_over_offer_words() -> None:
    signals = read_authorization_signals("We do not offer visa sponsorship. Visa support: none.")
    assert signals.no_sponsorship
    assert not signals.sponsorship_offered


# --------------------------------------------------------------------------- BF14


def test_blocklist_uses_normalised_names() -> None:
    assert blocklisted("Globex Labs Pvt. Ltd.", ["globex labs"]) == "globex labs"
    assert blocklisted("Initech Software", ["globex labs"]) is None


def test_bad_words_with_exceptions() -> None:
    texts = [("JD", "We are a staffing agency."), ("company about", "")]
    assert find_bad_word(texts, ["staffing"], []) is not None
    hit = find_bad_word(texts, ["staffing"], [])
    assert hit is not None
    assert hit.where == "JD"
    exempt = [("JD", "We are not a staffing agency, we build products.")]
    assert find_bad_word(exempt, ["staffing"], ["not a staffing agency"]) is None
    assert find_bad_word(texts, [], []) is None


def test_clearance_title_exclude_and_scam() -> None:
    assert clearance_required("Active TS/SCI clearance required") is not None
    assert clearance_required("No clearance needed for this role") is None
    assert title_excluded("Senior Java Lead", ["lead"]) == "lead"
    assert title_excluded("Leadership Programme Engineer", ["lead"]) is None
    assert scam_signal("Pay a small registration fee to confirm your seat") is not None
    assert scam_signal("We never charge candidates") is None
