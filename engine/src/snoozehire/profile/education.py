"""Form answers that follow from the fact bank's education and roles, and from the
currency the member's pay is given in (ON3, BF11).

Seen live on a SuccessFactors application form: "Academic/Professional
Qualifications", "Degree", "Major", "School/University", "Fresher / Experienced" and
"Currency" all went unanswered although the member's resume states them. Each answer
here is read from a fact, never guessed:

* the **education** fact ("B.Tech in Computer Science, Example University") gives the
  degree, its field and the institution; the qualification level (graduate, post
  graduate, doctorate, diploma) follows from the degree, and only once it is finished;
* **fresher or experienced** follows from whether the fact bank holds a dated
  full-time role (internships do not count);
* the **currency** is the one the member's pay is answered in for the job's country.

A dropdown gets an option only when exactly one option means the answer (exact first,
then whole words); otherwise the member is asked once, as before.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from snoozehire.contracts.resume import FactBank, FactKind, ScreeningQuestion

from .derived import offer

__all__ = [
    "Education",
    "currency_answer",
    "education_answer",
    "experience_level_answer",
    "latest_education",
]

_DEGREE = re.compile(
    r"\b(B\.?\s?Tech|B\.?\s?E|B\.?\s?Sc|B\.?\s?Com|BCA|BBA|B\.?\s?Arch|"
    r"M\.?\s?Tech|M\.?\s?E|M\.?\s?Sc|M\.?\s?Com|MCA|MBA|M\.?\s?S|"
    r"Ph\.?\s?D|Diploma|Bachelor of [A-Z][a-z]+(?: [A-Z][a-z]+)?|"
    r"Master of [A-Z][a-z]+(?: [A-Z][a-z]+)?)\b\.?"
)
_FIELD = re.compile(r"^\s*(?:in|of)\s+([^,;|()]+)")
_INSTITUTION = re.compile(
    r"\b(university|institute|college|school|academy|polytechnic|iit|nit|iiit|bits)\b", re.I
)

_QUALIFICATION_Q = re.compile(
    r"^\s*(?:highest\s+)?(?:(?:academic|educational|education|professional)\s*"
    r"(?:/\s*(?:academic|educational|professional)\s*)?)?"
    r"(?:qualifications?|level of education|education(?:al)? level|education)\s*$",
    re.I,
)
_DEGREE_Q = re.compile(r"^\s*(?:highest\s+)?degree(?:\s+(?:name|type|obtained|earned))?\s*$", re.I)
_MAJOR_Q = re.compile(
    r"^\s*(?:major|specialization|specialisation|field of study|stream|discipline|"
    r"branch(?: of study)?)\s*$",
    re.I,
)
_SCHOOL_Q = re.compile(
    r"^\s*(?:school|college|university|institute|institution)"
    r"(?:\s*(?:/|or)\s*(?:school|college|university|institute|institution))*"
    r"(?:\s+name)?\s*$",
    re.I,
)
_LEVEL_Q = re.compile(r"\bfresher\b|\bexperience (?:level|status)\b", re.I)
_CURRENCY_Q = re.compile(
    r"^\s*(?:(?:salary|ctc|pay|compensation|expected ctc|current ctc)\s+)?currency\b", re.I
)
"""A "Currency" field, also as a model rewords it ("Currency for Expected CTC (INR, USD,
...)", seen live)."""

_LEVEL_WORDS: dict[str, tuple[str, ...]] = {
    "bachelor": (
        "Graduate",
        "Graduation",
        "Bachelor's Degree",
        "Bachelors Degree",
        "Bachelor's",
        "Bachelors",
        "Bachelor",
        "UG",
    ),
    "master": (
        "Post Graduate",
        "Postgraduate",
        "Post Graduation",
        "Master's Degree",
        "Masters Degree",
        "Master's",
        "Masters",
        "Master",
        "PG",
    ),
    "doctorate": ("Doctorate", "PhD", "Ph.D"),
    "diploma": ("Diploma",),
}
_DEGREE_ALIASES: dict[str, tuple[str, ...]] = {
    "btech": ("B.Tech", "BTech", "B. Tech", "Bachelor of Technology", "B.E./B.Tech", "B.Tech/B.E."),
    "be": ("B.E.", "BE", "Bachelor of Engineering", "B.E./B.Tech", "B.Tech/B.E."),
    "bsc": ("B.Sc", "BSc", "Bachelor of Science"),
    "bcom": ("B.Com", "BCom", "Bachelor of Commerce"),
    "bca": ("BCA", "Bachelor of Computer Applications"),
    "bba": ("BBA", "Bachelor of Business Administration"),
    "mtech": ("M.Tech", "MTech", "Master of Technology", "M.E./M.Tech", "M.Tech/M.E."),
    "me": ("M.E.", "ME", "Master of Engineering", "M.E./M.Tech", "M.Tech/M.E."),
    "msc": ("M.Sc", "MSc", "Master of Science"),
    "ms": ("M.S.", "MS", "Master of Science"),
    "mca": ("MCA", "Master of Computer Applications"),
    "mba": ("MBA", "Master of Business Administration"),
    "phd": ("Ph.D", "PhD", "Doctor of Philosophy"),
}
_CURRENCY_NAMES: dict[str, tuple[str, ...]] = {
    "INR": ("Indian Rupee", "Indian Rupees", "Rupee", "Rupees"),
    "USD": ("US Dollar", "U.S. Dollar", "United States Dollar"),
    "EUR": ("Euro",),
    "GBP": ("Pound Sterling", "British Pound"),
    "SGD": ("Singapore Dollar",),
    "AED": ("UAE Dirham", "Dirham"),
    "CAD": ("Canadian Dollar",),
    "AUD": ("Australian Dollar",),
}


@dataclass(frozen=True, slots=True)
class Education:
    """What one education fact states: the degree (as written), its field, the
    institution and the qualification level; ``finished`` when its end has passed."""

    degree: str
    field: str | None
    institution: str | None
    level: str | None
    finished: bool


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def _level(degree: str) -> str | None:
    key = _key(degree)
    if key.startswith("phd"):
        return "doctorate"
    if key.startswith("diploma"):
        return "diploma"
    if key.startswith(("b", "bachelor")):
        return "bachelor"
    if key.startswith(("m", "master")):
        return "master"
    return None


def _ended(end: str | None, today: date) -> bool:
    if end is None or end == "present":
        return False
    year = int(end[:4])
    month = int(end[5:7]) if len(end) == 7 else 12
    return (year, month) < (today.year, today.month)


def latest_education(bank: FactBank | None, today: date) -> Education | None:
    """The newest education fact whose degree can be read, or None."""
    if bank is None:
        return None
    found: list[tuple[str, Education]] = []
    for item in bank.items:
        if item.kind is not FactKind.EDUCATION:
            continue
        match = _DEGREE.search(item.text)
        if match is None:
            continue
        degree = match.group(0).strip().rstrip(".")
        field_match = _FIELD.match(item.text[match.end() :])
        field = field_match.group(1).strip() if field_match else None
        institution = next(
            (part.strip() for part in item.text.split(",") if _INSTITUTION.search(part)), None
        )
        if institution is not None and match.group(0) in institution:
            institution = None  # the degree's own segment, not an institution
        found.append(
            (
                item.end or item.start or "",
                Education(degree, field, institution, _level(degree), _ended(item.end, today)),
            )
        )
    if not found:
        return None
    return max(found, key=lambda pair: "9999" if pair[0] == "present" else pair[0])[1]


def _degree_names(degree: str) -> tuple[str, ...]:
    key = _key(degree)
    return (degree, *_DEGREE_ALIASES.get(key, ()))


def education_answer(question: ScreeningQuestion, bank: FactBank | None, today: date) -> str | None:
    """The qualification, degree, major or institution an education question asks for,
    from the newest education fact; None when the question is another one or the fact
    does not state it."""
    text = question.text
    asks = (
        "qualification"
        if _QUALIFICATION_Q.search(text)
        else "degree"
        if _DEGREE_Q.search(text)
        else "major"
        if _MAJOR_Q.search(text)
        else "school"
        if _SCHOOL_Q.search(text)
        else None
    )
    if asks is None:
        return None
    education = latest_education(bank, today)
    if education is None:
        return None
    if asks == "qualification":
        if not education.finished or education.level is None:
            return None
        # The level first, also for a dropdown whose options are not known yet (seen live:
        # the long "B.Tech in ..." matched no option of a qualification list).
        written = (
            f"{education.degree} in {education.field}" if education.field else education.degree
        )
        return offer(
            question, _LEVEL_WORDS[education.level], _degree_names(education.degree), [written]
        )
    if asks == "degree":
        return offer(question, _degree_names(education.degree))
    if asks == "major":
        return None if education.field is None else offer(question, [education.field])
    return None if education.institution is None else offer(question, [education.institution])


def _has_full_time_role(bank: FactBank | None) -> bool | None:
    if bank is None:
        return None
    roles = [i for i in bank.items if i.kind is FactKind.ROLE and i.start is not None]
    if not roles:
        return None
    return any("intern" not in i.text.casefold() for i in roles)


def experience_level_answer(question: ScreeningQuestion, bank: FactBank | None) -> str | None:
    """ "Fresher / Experienced": Experienced with a dated full-time role in the fact bank,
    Fresher with dated internships only; None without dated roles."""
    if not _LEVEL_Q.search(question.text):
        return None
    full_time = _has_full_time_role(bank)
    if full_time is None:
        return None
    if full_time:
        return offer(question, ["Experienced", "Experienced Professional", "Professional"])
    return offer(question, ["Fresher", "Fresh Graduate", "Entry Level"])


def currency_answer(question: ScreeningQuestion, currency: str | None) -> str | None:
    """ "Currency" (next to the CTC fields): the currency the member's pay is answered in
    for this job, by its code or its name."""
    if currency is None or not _CURRENCY_Q.search(question.text):
        return None
    code = currency.upper()
    names: Sequence[str] = _CURRENCY_NAMES.get(code, ())
    return offer(question, [code, *names])
