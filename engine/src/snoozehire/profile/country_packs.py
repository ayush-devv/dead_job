"""Country packs: the fields, question patterns and answer formats each country needs
(ON4, BF12, BF13).

* **India (IN):** CTC in lakhs per annum, notice period, relocation; Naukri-style
  questions ("current CTC", "expected CTC in LPA").
* **United States (US):** work authorisation and sponsorship, voluntary EEO questions
  (gender, race, veteran, disability) defaulting to "prefer not to say" (ON3).
* **United Kingdom and EU (GB, EU members):** right to work, GDPR consent checkboxes
  (answered only from the member's standing answer, never assumed).

Packs are plain data: contributors add a country by adding a :class:`CountryPack`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

__all__ = [
    "EEO_DEFAULT",
    "PACKS",
    "CountryPack",
    "FieldKey",
    "SalaryStyle",
    "currency_for",
    "match_field",
    "pack_for",
]

EEO_DEFAULT = "prefer not to say"
"""The default answer to voluntary EEO / diversity questions (ON3)."""


class FieldKey(StrEnum):
    """Profile-backed answers a country pack can route a question to."""

    CURRENT_PAY = "current_pay"
    EXPECTED_PAY = "expected_pay"
    NOTICE_PERIOD = "notice_period"
    RELOCATION = "relocation"
    EEO = "eeo"
    GDPR_CONSENT = "gdpr_consent"
    TOTAL_EXPERIENCE = "total_experience"
    SKILL_EXPERIENCE = "skill_experience"
    CURRENT_CITY = "current_city"


class SalaryStyle(StrEnum):
    """How pay is usually asked for."""

    LAKHS = "lakhs"
    ANNUAL = "annual"


_COMMON: tuple[tuple[FieldKey, re.Pattern[str]], ...] = (
    (
        FieldKey.SKILL_EXPERIENCE,
        # Seen live: "... experience you have in total?" read as a skill named "total".
        re.compile(
            r"\byears?\b.*\b(experience|worked|working)\b.*\b(with|in|using|on)\b"
            r"\s+(?!(total|all|overall)\b)\S+",
            re.I,
        ),
    ),
    (
        FieldKey.TOTAL_EXPERIENCE,
        re.compile(
            r"\b(total|overall|how many|number of)\b.*\byears?\b.*\bexperience\b|\byears of experience\b"
            # Seen live (SuccessFactors): a bare "Total Experience" label, in years.
            r"|^\s*(total|overall)\s+(work\s+|professional\s+|it\s+)?experience"
            r"(\s*\(\s*(in\s+)?(years?|yrs)\s*\))?\s*$",
            re.I,
        ),
    ),
    (
        FieldKey.NOTICE_PERIOD,
        re.compile(
            r"\b(notice period|serving notice|how soon can you (join|start)|earliest (start|joining) date|join within)\b"
            # Seen live: "In how many days can you join us?" parked a job.
            r"|\b(in )?how many days (can|will|would) you (be able to )?(join|start)\b",
            re.I,
        ),
    ),
    (FieldKey.RELOCATION, re.compile(r"\b(relocat\w*|willing to move|open to moving)\b", re.I)),
    (
        FieldKey.EXPECTED_PAY,
        re.compile(
            r"\b(expected|desired|expectation)\b.*\b(ctc|salary|compensation|pay)\b|\bsalary expectations?\b",
            re.I,
        ),
    ),
    (
        FieldKey.CURRENT_PAY,
        re.compile(r"\b(current|present|last drawn)\b.*\b(ctc|salary|compensation|pay)\b", re.I),
    ),
    (
        FieldKey.CURRENT_CITY,
        re.compile(
            r"\b(current (city|location)|where are you (currently )?(based|located))\b", re.I
        ),
    ),
)

_EEO = re.compile(
    r"\b(gender|sex|race|racial|ethnicity|ethnic|hispanic|latino|veteran|disability|disabled|"
    r"sexual orientation|transgender|pronouns|self[- ]identify|voluntary self)\b",
    re.I,
)
_GDPR = re.compile(
    r"\b(gdpr|privacy (notice|policy)|data protection|consent to (the )?(processing|storage|use)|"
    r"process(ing)? (of )?my personal data|retain my (data|information)|"
    # Seen live (Ceipal): "Choose one of the Consent Request for job" / "Consent for all
    # jobs": consent for the employer to keep the profile for its openings.
    r"consent requests?|consent for (all|this|future|other) (jobs?|openings?|roles?|positions?))\b",
    re.I,
)

_EU = frozenset(
    [
        "AT",
        "BE",
        "BG",
        "HR",
        "CY",
        "CZ",
        "DK",
        "EE",
        "FI",
        "FR",
        "DE",
        "GR",
        "HU",
        "IE",
        "IT",
        "LV",
        "LT",
        "LU",
        "MT",
        "NL",
        "PL",
        "PT",
        "RO",
        "SK",
        "SI",
        "ES",
        "SE",
    ]
)


@dataclass(frozen=True, slots=True)
class CountryPack:
    """Fields, answer formats and question patterns for one country or region (ON4)."""

    code: str
    name: str
    countries: frozenset[str]
    currency: str
    salary_style: SalaryStyle
    profile_fields: tuple[FieldKey, ...]
    eeo_questions: bool = False
    gdpr_consent: bool = False
    sources: tuple[str, ...] = ()
    extra_patterns: tuple[tuple[FieldKey, re.Pattern[str]], ...] = field(default=())

    def covers(self, country: str) -> bool:
        """True when ``country`` (ISO alpha-2) belongs to this pack."""
        return country.upper() in self.countries


PACKS: tuple[CountryPack, ...] = (
    CountryPack(
        code="IN",
        name="India",
        countries=frozenset({"IN"}),
        currency="INR",
        salary_style=SalaryStyle.LAKHS,
        profile_fields=(
            FieldKey.CURRENT_PAY,
            FieldKey.EXPECTED_PAY,
            FieldKey.NOTICE_PERIOD,
            FieldKey.RELOCATION,
        ),
        sources=("naukri", "linkedin"),
        extra_patterns=(
            # Expected first: "Expected CTC" also contains "CTC".
            (FieldKey.EXPECTED_PAY, re.compile(r"\b(expected|desired) (ctc|lpa)\b|\bectc\b", re.I)),
            (FieldKey.CURRENT_PAY, re.compile(r"\b(current|present) (ctc|lpa)\b|\bctc\b", re.I)),
        ),
    ),
    CountryPack(
        code="US",
        name="United States",
        countries=frozenset({"US"}),
        currency="USD",
        salary_style=SalaryStyle.ANNUAL,
        profile_fields=(FieldKey.EXPECTED_PAY, FieldKey.RELOCATION),
        eeo_questions=True,
        sources=("linkedin", "greenhouse", "lever", "workday", "ashby"),
    ),
    CountryPack(
        code="UK-EU",
        name="United Kingdom and European Union",
        countries=frozenset({"GB", *_EU}),
        currency="GBP",
        salary_style=SalaryStyle.ANNUAL,
        profile_fields=(FieldKey.EXPECTED_PAY, FieldKey.NOTICE_PERIOD, FieldKey.RELOCATION),
        gdpr_consent=True,
        sources=("linkedin", "greenhouse", "lever", "workday", "ashby"),
    ),
)
"""The shipped packs; contributions add more (ON4)."""


def pack_for(country: str | None) -> CountryPack | None:
    """The pack covering ``country``, if any."""
    if not country:
        return None
    return next((p for p in PACKS if p.covers(country)), None)


def currency_for(country: str | None) -> str | None:
    """The usual pay currency for ``country`` (EUR for euro countries in the UK/EU pack)."""
    pack = pack_for(country)
    if pack is None or country is None:
        return None
    if pack.code == "UK-EU" and country.upper() != "GB":
        return "EUR" if country.upper() not in {"BG", "CZ", "DK", "HU", "PL", "RO", "SE"} else None
    return pack.currency


def match_field(question: str, country: str | None) -> FieldKey | None:
    """Which profile-backed field a question asks for (pack patterns first)."""
    if _EEO.search(question):
        return FieldKey.EEO
    if _GDPR.search(question):
        return FieldKey.GDPR_CONSENT
    pack = pack_for(country)
    patterns = (*(pack.extra_patterns if pack else ()), *_COMMON)
    for key, pattern in patterns:
        if pattern.search(question):
            return key
    return None
