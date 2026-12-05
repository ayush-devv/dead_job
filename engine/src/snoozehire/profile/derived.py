"""Routine form answers the engine already knows as facts (ON3, BF11).

Many application forms ask the same housekeeping questions before anything about the
job: the country you live in, your phone's country code and type, and how you heard
about the job. A run may only enter values it can trace to the member's data (QA1), so
without these a form stalls on step 1 (seen live on a Phenom portal, 1 December 2026).
Each answer here is derived from a fact, never guessed:

* **country** and **phone country code**: from the profile's contact country;
* **phone type**: "Mobile" only when the number is a mobile number by the country's
  numbering plan (India: 10 digits starting 6-9); anything else is asked once;
* **how you heard about the job**: where the engine actually found it (LinkedIn,
  Indeed, the company's own site), from the posting's first sighting.

An answer is offered only when exactly one of the field's options means it (or the
field is free text); otherwise None, and the job asks the member once as before.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from snoozehire.contracts.jobs import JobPosting, SourceKind
from snoozehire.contracts.resume import ContactInfo, FieldType, ScreeningQuestion

__all__ = [
    "COUNTRIES",
    "NATIONALITIES",
    "TRUTH_DECLARATION",
    "Country",
    "asks_which_citizenship",
    "citizenship_answer",
    "contact_answer",
    "found_on",
    "offer",
    "plain_question",
    "source_answer",
]

_LABEL_MARKS = re.compile(r"^[\s*]+|[\s:*]+$")
_PICK_PROMPT = re.compile(
    r"(?<=[^\s*])\s*\*\s*(?:please\s+)?(?:select|choose)\b[^*]*$|"
    r"\s+(?:please\s+)?(?:select|choose)\s+an?\s+option\W*$",
    re.IGNORECASE,
)
"""A combobox's placeholder read into its label: "School * Select an option"."""


def plain_question(question: ScreeningQuestion) -> ScreeningQuestion:
    """The question without a form label's marks: "Country/Region of Residence:*" is
    asked as "Country/Region of Residence" (seen live on SuccessFactors, whose labels
    all end in a colon), and "School * Select an option" as "School" (seen live: an
    accessible combobox name, so the education rule never matched). The rules below read
    the words, not the punctuation."""
    text = _LABEL_MARKS.sub("", _PICK_PROMPT.sub("", question.text)) or _LABEL_MARKS.sub(
        "", question.text
    )
    if not text or text == question.text:
        return question
    return question.model_copy(update={"text": text})


@dataclass(frozen=True, slots=True)
class Country:
    """A country's names and international calling code."""

    name: str
    calling_code: str
    aliases: tuple[str, ...] = ()


COUNTRIES: dict[str, Country] = {
    "IN": Country("India", "+91", ("Bharat",)),
    "US": Country("United States", "+1", ("United States of America", "USA", "US")),
    "GB": Country("United Kingdom", "+44", ("UK", "Great Britain", "England")),
    "CA": Country("Canada", "+1"),
    "AU": Country("Australia", "+61"),
    "NZ": Country("New Zealand", "+64"),
    "SG": Country("Singapore", "+65"),
    "AE": Country("United Arab Emirates", "+971", ("UAE",)),
    "DE": Country("Germany", "+49", ("Deutschland",)),
    "NL": Country("Netherlands", "+31", ("The Netherlands", "Holland")),
    "IE": Country("Ireland", "+353"),
    "FR": Country("France", "+33"),
    "ES": Country("Spain", "+34"),
    "IT": Country("Italy", "+39"),
    "PT": Country("Portugal", "+351"),
    "BE": Country("Belgium", "+32"),
    "AT": Country("Austria", "+43"),
    "CH": Country("Switzerland", "+41"),
    "SE": Country("Sweden", "+46"),
    "DK": Country("Denmark", "+45"),
    "NO": Country("Norway", "+47"),
    "FI": Country("Finland", "+358"),
    "PL": Country("Poland", "+48"),
    "JP": Country("Japan", "+81"),
    "HK": Country("Hong Kong", "+852"),
    "MY": Country("Malaysia", "+60"),
    "PH": Country("Philippines", "+63"),
    "IL": Country("Israel", "+972"),
}

_NOT_RESIDENCE = re.compile(
    r"\b(citizen|nationalit|passport|authori[sz]|visa|sponsor|born|birth|work in|relocat|"
    r"code|phone|state|province)\b",
    re.IGNORECASE,
)
_COUNTRY_Q = re.compile(
    r"^\s*(?:current\s+|home\s+)?country(?:\s*/\s*region)?(?:\s+of\s+residence)?\s*\*?\s*$|"
    r"\bcountry\s+(?:of|you)\s+(?:residence|live)\b|\bwhich country do you live\b",
    re.IGNORECASE,
)
_PHONE_CODE_Q = re.compile(
    r"\b(?:country|dial(?:l)?ing|calling|phone|mobile)\s+(?:phone\s+)?(?:country\s+)?code\b|"
    r"\bcountry\s+code\b|\bdial(?:l)?ing\s+code\b",
    re.IGNORECASE,
)
# SuccessFactors labels the phone's code "Country/Region Code". On its own the label
# could also mean a code like "IN", so it is answered only from a list of options that
# offers the calling code ("India (+91)"), never typed as free text.
_REGION_CODE_Q = re.compile(r"^\s*country\s*/\s*region\s+code\s*$", re.IGNORECASE)
_PHONE_TYPE_Q = re.compile(
    r"\b(?:device|phone|number|contact)\s+type\b|\btype\s+of\s+(?:phone|number|device)\b",
    re.IGNORECASE,
)
_SOURCE_Q = re.compile(
    r"\bhow\s+did\s+you\s+(?:hear|find|learn|come\s+across)\b|\bwhere\s+did\s+you\s+"
    r"(?:hear|find|see|learn)\b|\b(?:applicant|candidate|referral|job|application)\s+source\b|"
    r"^\s*source\s*\*?\s*$",
    re.IGNORECASE,
)
_REFERRED = re.compile(r"\b(?:referr|employee|recruiter|agency)\b", re.IGNORECASE)
_IN_MOBILE = re.compile(r"^(?:\+?91|0)?[6-9]\d{9}$")
_COMPANY_SITE = ("company website", "career site", "careers site", "careers page", "website")
_BOARDS = {
    "linkedin.com": "LinkedIn",
    "indeed.com": "Indeed",
    "indeed.co.in": "Indeed",
    "naukri.com": "Naukri",
    "glassdoor.com": "Glassdoor",
    "glassdoor.co.in": "Glassdoor",
    "monster.com": "Monster",
    "foundit.in": "Foundit",
    "ziprecruiter.com": "ZipRecruiter",
    "wellfound.com": "Wellfound",
    "instahyre.com": "Instahyre",
}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9+]+", " ", text.casefold()).strip()


def _pick(options: Sequence[str], wanted: Sequence[str]) -> str | None:
    """The one option that names any of ``wanted``: an exact match first, then an option
    starting with it, then one containing it, as whole words. None when none do, or
    several at the first step that finds any (BF11). Seen live: "Graduate" is
    "Graduate/University", not "Post Graduate"."""
    keys = [_norm(w) for w in wanted if w.strip()]
    exact = {o for o in options if _norm(o) in keys}
    if len(exact) == 1:
        return exact.pop()
    if exact:
        return None
    leading = {o for o in options for k in keys if re.match(rf"{re.escape(k)}(?:\s|$)", _norm(o))}
    if len(leading) == 1:
        return leading.pop()
    if leading:
        return None
    contains = {
        o for o in options for k in keys if re.search(rf"(?:^|\s){re.escape(k)}(?:\s|$)", _norm(o))
    }
    return contains.pop() if len(contains) == 1 else None


def _offer(question: ScreeningQuestion, wanted: Sequence[str]) -> str | None:
    """``wanted[0]`` for a free-text field, else the one option that means it."""
    if question.field_type in {FieldType.SELECT, FieldType.RADIO} and question.options:
        return _pick(question.options, wanted)
    if question.field_type in {FieldType.TEXT, FieldType.TEXTAREA}:
        return wanted[0]
    return None


def offer(question: ScreeningQuestion, *groups: Sequence[str]) -> str | None:
    """The answer from the first group that settles it: for a free-text field the first
    group's first value; for a dropdown or radio the one option a group names (an exact
    match first, then whole words), trying the groups in order. None when no group names
    exactly one option: the member is asked (BF11)."""
    for wanted in groups:
        if not wanted:
            continue
        answer = _offer(question, wanted)
        if answer is not None:
            return answer
    return None


def contact_answer(question: ScreeningQuestion, contact: ContactInfo) -> str | None:
    """Country, phone country code or phone type, from the member's contact details."""
    text = " ".join(question.text.split())
    country = COUNTRIES.get((contact.country or "").upper())
    if country is None:
        return None
    region_code = bool(_REGION_CODE_Q.search(text))
    if _PHONE_CODE_Q.search(text) or region_code:
        if region_code and question.field_type not in {FieldType.SELECT, FieldType.RADIO}:
            return None
        digits = country.calling_code.lstrip("+")
        return _offer(
            question,
            [
                country.calling_code,
                f"{country.name} ({country.calling_code})",
                f"{country.name} {country.calling_code}",
                f"{country.name} (+{digits})",
                f"{country.calling_code} {country.name}",
            ],
        )
    if _PHONE_TYPE_Q.search(text):
        phone = re.sub(r"[\s()-]", "", contact.phone or "")
        if (contact.country or "").upper() == "IN" and _IN_MOBILE.match(phone):
            return _offer(question, ["Mobile", "Mobile phone", "Cell", "Cell phone", "Cellular"])
        return None
    if _COUNTRY_Q.search(text) and not _NOT_RESIDENCE.search(text):
        return _offer(question, [country.name, *country.aliases])
    return None


_WHICH_CITIZENSHIP = re.compile(
    r"^\s*(?:country(?:\s*/\s*region)?\s+of\s+)?(?:citizenship|nationality)\s*\*?\s*$|"
    r"\b(?:country|region)\b[^?]{0,20}\b(?:citizenship|nationality)\b|"
    r"\bwhat is your (?:citizenship|nationality)\b|\bwhich country are you a citizen\b",
    re.IGNORECASE,
)


def asks_which_citizenship(question: ScreeningQuestion) -> bool:
    """True for "Country of citizenship" or "Nationality": a question asking for a
    country, not a yes/no one ("Are you a citizen of India?")."""
    return bool(_WHICH_CITIZENSHIP.search(" ".join(question.text.split())))


TRUTH_DECLARATION = "truth_declaration"
"""The standing answer that lets the engine tick "the information I gave is true"
declarations (opt-in, the member's choice)."""
_DECLARES_TRUE = re.compile(
    r"\b(?:confirm|declare|certify|affirm|attest)\b.{0,160}\b(?:true|correct|accurate|complete)\b"
    r"|\b(?:true|correct|accurate)\b.{0,40}\bto the best of my knowledge\b",
    re.IGNORECASE | re.DOTALL,
)
_NOT_ONLY_TRUTH = re.compile(
    r"\b(?:background (?:check|verification|screening)|terms (?:of (?:use|service)|and conditions)|"
    r"privacy (?:policy|notice)|waive\w*|arbitration|non[- ]?compete|bond|relocat\w*|"
    r"consent to (?:the )?(?:processing|sharing|share|transfer)|marketing|newsletter|"
    r"drug (?:test|screen)\w*|credit check|criminal|sponsor\w*|visa)\b",
    re.IGNORECASE,
)


def is_truth_declaration(question: ScreeningQuestion) -> bool:
    """True for a box that only declares the application's information true ("I hereby
    confirm ... all information ... is true and correct", seen live); False when it
    also agrees to anything else (a background check, terms, a waiver, data sharing)."""
    text = question.text
    return bool(_DECLARES_TRUE.search(text)) and not _NOT_ONLY_TRUTH.search(text)


NATIONALITIES: dict[str, tuple[str, ...]] = {
    "IN": ("Indian",),
    "US": ("American",),
    "GB": ("British",),
    "CA": ("Canadian",),
    "AU": ("Australian",),
    "NZ": ("New Zealander",),
    "SG": ("Singaporean",),
    "AE": ("Emirati",),
    "DE": ("German",),
    "NL": ("Dutch",),
    "IE": ("Irish",),
    "FR": ("French",),
    "ES": ("Spanish",),
    "IT": ("Italian",),
    "PT": ("Portuguese",),
    "BE": ("Belgian",),
    "AT": ("Austrian",),
    "CH": ("Swiss",),
    "SE": ("Swedish",),
    "DK": ("Danish",),
    "NO": ("Norwegian",),
    "FI": ("Finnish",),
    "PL": ("Polish",),
    "JP": ("Japanese",),
    "HK": ("Hong Konger",),
    "MY": ("Malaysian",),
    "PH": ("Filipino",),
    "IL": ("Israeli",),
}
"""The word for a citizen of each country ("Indian"): seen live, a "Nationality"
dropdown listed these, not country names."""
_NATIONALITY_WORD = re.compile(r"\bnationality\b", re.IGNORECASE)


def citizenship_answer(question: ScreeningQuestion, citizen_of: Sequence[str]) -> str | None:
    """The country the member is a citizen of, for a "which country" question, from the
    work-authorisation records; None unless exactly one is recorded. A "Nationality"
    question gets the citizen word first ("Indian"), then the country's names."""
    if not asks_which_citizenship(question) or len(set(citizen_of)) != 1:
        return None
    code = next(iter(citizen_of)).upper()
    country = COUNTRIES.get(code)
    if country is None:
        return None
    names = [country.name, *country.aliases]
    if _NATIONALITY_WORD.search(question.text):
        return offer(question, NATIONALITIES.get(code, ()), names)
    return _offer(question, names)


def found_on(posting: JobPosting) -> str | None:
    """Where the engine first found ``posting``: a job board's name, ``"company
    website"`` for the employer's own pages, or None when it cannot say."""
    if not posting.source_refs:
        return None
    first = min(posting.source_refs, key=lambda r: r.seen_at)
    if first.source in {
        SourceKind.LINKEDIN_SEARCH,
        SourceKind.LINKEDIN_POST,
        SourceKind.JOB_ALERT_EMAIL,
    }:
        return "LinkedIn"
    if first.source in {SourceKind.ATS_BOARD_API, SourceKind.COMPANY_PAGE}:
        return "company website"
    if first.source is SourceKind.JOBSPY and first.url:
        host = (urlsplit(first.url).hostname or "").lower()
        for domain, name in _BOARDS.items():
            if host == domain or host.endswith("." + domain):
                return name
    return None


def source_answer(question: ScreeningQuestion, source: str | None) -> str | None:
    """The truthful answer to "How did you hear about us?" for a job found on
    ``source`` (see :func:`found_on`); None for a referral question or no source."""
    text = " ".join(question.text.split())
    if source is None or not _SOURCE_Q.search(text) or _REFERRED.search(text):
        return None
    if source == "company website":
        return _offer(question, list(_COMPANY_SITE))
    return _offer(question, [source])
