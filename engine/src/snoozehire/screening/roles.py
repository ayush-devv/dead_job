"""Role family, level and years-of-experience rules (A4, Q1, ON9).

SnoozeHire applies to software-engineering roles only (Q1). :func:`role_family` reads a
title: a clearly non-engineering title ("Sales Manager", "Recruiter") is not an SDE
role; otherwise the most specific family wins (``ml`` before ``backend`` before
``general``). :func:`infer_level` maps titles and source seniority labels to the
:class:`~snoozehire.contracts.resume.Level` ladder, and :func:`years_required` reads
the experience a JD asks for ("3+ years", "minimum of 5 years").
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from snoozehire.contracts.config import RoleFamily
from snoozehire.contracts.jobs import normalize_title
from snoozehire.contracts.resume import Level

__all__ = [
    "RoleCheck",
    "YearsRequirement",
    "infer_level",
    "role_family",
    "years_required",
]

# Families in priority order: the first whose pattern matches the title wins.
_FAMILY_PATTERNS: tuple[tuple[RoleFamily, re.Pattern[str]], ...] = (
    (
        RoleFamily.ML,
        re.compile(
            r"\b(?:machine learning|ai|artificial intelligence|deep learning|computer vision|"
            r"nlp|llm|genai|generative ai|applied scientist|research engineer|mlops)\b"
        ),
    ),
    (
        RoleFamily.DATA,
        re.compile(r"\b(?:data engineer|data engineering|big data|etl|analytics engineer)\b"),
    ),
    (
        RoleFamily.SECURITY,
        re.compile(r"\b(?:security engineer|appsec|application security|security software)\b"),
    ),
    (
        RoleFamily.INFRA,
        re.compile(
            r"\b(?:site reliability|sre|devops|dev ops|platform engineer|infrastructure|infra|"
            r"cloud engineer|systems engineer|reliability engineer|build engineer|devsecops)\b"
        ),
    ),
    (
        RoleFamily.EMBEDDED,
        re.compile(r"\b(?:embedded|firmware|kernel|device driver|iot|rtos)\b"),
    ),
    (
        RoleFamily.MOBILE,
        re.compile(r"\b(?:mobile|ios|android|flutter|react native|kotlin multiplatform|swift)\b"),
    ),
    (RoleFamily.FULL_STACK, re.compile(r"\b(?:full stack|fullstack|mern|mean stack)\b")),
    (
        RoleFamily.FRONTEND,
        re.compile(r"\b(?:front end|ui engineer|ui developer|web developer|react|angular|vue)\b"),
    ),
    (
        RoleFamily.BACKEND,
        re.compile(
            r"\b(?:back end|server side|api engineer|java developer|python developer|"
            r"golang|go developer|node js developer|node developer|ruby developer|"
            r"php developer|net developer|c developer|scala developer|rust developer)\b"
        ),
    ),
    (
        RoleFamily.GENERAL,
        re.compile(
            r"\b(?:software|developer|programmer|sde|swe|sdet|engineer|member of technical staff|"
            r"mts|coder|application engineer|development engineer)\b"
        ),
    ),
)

_NOT_SDE = re.compile(
    r"\b(?:sales|account executive|account manager|business development|marketing|recruiter|"
    r"recruiting|talent acquisition|human resources|hr|accountant|finance|legal|counsel|"
    r"customer success|customer support|support engineer|technical support|helpdesk|"
    r"help desk|designer|ux researcher|product manager|program manager|project manager|"
    r"scrum master|business analyst|data analyst|financial analyst|operations|administrator|"
    r"admin|teacher|tutor|nurse|driver|technician|mechanical|civil|electrical engineer|"
    r"chemical|manual tester|manual testing|qa analyst|copywriter|content writer|"
    r"engineering manager|director|vice president|vp|head of|chief|solutions engineer|"
    r"solutions architect|sales engineer|field engineer|presales|pre sales)\b"
)


@dataclass(frozen=True, slots=True)
class RoleCheck:
    """Role family of a title; ``family`` None means not an SDE role."""

    family: RoleFamily | None
    detail: str


def role_family(title: str) -> RoleCheck:
    """Classify a job title into an SDE role family, or None when it is not one (Q1)."""
    norm = normalize_title(title)
    excluded = _NOT_SDE.search(norm)
    for family, pattern in _FAMILY_PATTERNS:
        if pattern.search(norm):
            if excluded and not _engineering_dominates(norm):
                return RoleCheck(None, f"'{title}' is not an SDE role ({excluded.group(0)})")
            return RoleCheck(family, f"role family {family.value}")
    if excluded:
        return RoleCheck(None, f"'{title}' is not an SDE role ({excluded.group(0)})")
    return RoleCheck(None, f"'{title}' is not recognised as an SDE role")


def _engineering_dominates(norm: str) -> bool:
    """True when the title is an engineering job despite a non-SDE word in it.

    "Senior Software Engineer, Sales Platform" is an engineer; "Sales Engineer" and
    "Engineering Manager" are not.
    """
    if re.search(r"\b(?:engineering manager|director|vice president|vp|head of|chief)\b", norm):
        return False
    if re.search(r"\b(?:sales|support|solutions|customer)\s+engineer\b", norm):
        return False
    return bool(re.search(r"\b(?:software|developer|programmer|sde|swe)\b", norm))


# --------------------------------------------------------------------------- level

_LEVEL_WORDS: tuple[tuple[re.Pattern[str], Level], ...] = (
    (re.compile(r"\b(?:intern|internship|apprentice)\b"), Level.INTERN),
    (
        re.compile(
            r"\b(?:new grad|new graduate|graduate|fresher|freshers|entry level|campus|trainee)\b"
        ),
        Level.NEW_GRAD,
    ),
    (re.compile(r"\bprincipal\b"), Level.PRINCIPAL),
    (re.compile(r"\bstaff\b"), Level.STAFF),
    # "Software Engineer - Manager" (seen live): a senior grade, not an SDE role.
    (re.compile(r"\b(?:senior|lead|tech lead|manager)\b"), Level.SENIOR),
    (re.compile(r"\bjunior\b|\bassociate software\b"), Level.SDE_1),
)
_LEVEL_NUMBER = re.compile(
    r"\b(?:engineer|developer|sde|swe|software development engineer|programmer|mts)\s+([1-5])\b"
)
_NUMBER_LEVELS = {
    "1": Level.SDE_1,
    "2": Level.SDE_2,
    "3": Level.SDE_3,
    "4": Level.SENIOR,
    "5": Level.STAFF,
}
_SENIORITY_LABELS: tuple[tuple[str, Level], ...] = (
    ("internship", Level.INTERN),
    ("intern", Level.INTERN),
    ("entry", Level.SDE_1),
    ("associate", Level.SDE_1),
    ("junior", Level.SDE_1),
    ("mid senior", Level.SENIOR),
    ("senior", Level.SENIOR),
    ("director", Level.PRINCIPAL),
    ("executive", Level.PRINCIPAL),
)


def infer_level(title: str, seniority: str | None = None) -> Level | None:
    """Infer the level from the title, then the source's seniority label; None if unclear.

    "Member of Technical Staff" is not "staff": MTS levels vary by company.
    """
    norm = normalize_title(title)
    norm_no_mts = re.sub(r"\bmember of technical staff\b", "mts", norm)
    for pattern, level in _LEVEL_WORDS:
        if pattern.search(norm_no_mts):
            return level
    number = _LEVEL_NUMBER.search(norm_no_mts)
    if number:
        return _NUMBER_LEVELS[number.group(1)]
    if seniority:
        label = normalize_title(seniority)
        if "mid senior" in label:
            return None  # LinkedIn's "Mid-Senior level" spans SDE 2 to senior
        for word, level in _SENIORITY_LABELS:
            if word in label:
                return level
    return None


# --------------------------------------------------------------------------- years

_YEARS = re.compile(
    r"(?<![\d.])(?P<min>\d{1,2}(?:\.\d)?)\s*(?:\+|plus)?\s*(?:(?:-|\u2013|\u2014|to)\s*(?P<max>\d{1,2})\s*\+?\s*)?"
    r"(?:years?|yrs?)\b(?=(?P<after>[^.\n;]{0,60}))",
    re.IGNORECASE,
)
_YEARS_CONTEXT = re.compile(
    r"\b(?:experience|exp|industry|professional|relevant|working|work|hands on|hands-on|"
    r"developing|building|programming|coding|software)\b",
    re.IGNORECASE,
)
_YEARS_BEFORE = re.compile(
    r"\b(?:minimum|min|at least|over|more than|require[sd]?|need|with)\b[^.\n;]{0,15}$",
    re.IGNORECASE,
)
_YEARS_NOT_EXPERIENCE = re.compile(
    r"\b(?:old|history|anniversary|founded|in business|warranty|of age|ago|degree|"
    # Seen live: "30 years of quarterly profitability" skipped a 2.5-5 year job.
    r"profit\w*|revenue|legacy|heritage|track record|existence|excellence)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class YearsRequirement:
    """The experience a JD asks for (A4)."""

    min_years: float
    max_years: float | None
    text: str


def years_required(text: str) -> YearsRequirement | None:
    """Return the highest minimum-years requirement in ``text``, or None.

    Only figures tied to experience count ("3+ years of experience", "minimum 5 yrs"),
    not "founded 20 years ago". When a JD asks for several, the largest minimum is the
    real bar ("5+ years overall, 2+ years of Kafka" -> 5).
    """
    best: YearsRequirement | None = None
    for match in _YEARS.finditer(text):
        after = match.group("after") or ""
        before = text[max(0, match.start() - 30) : match.start()]
        if _YEARS_NOT_EXPERIENCE.search(after[:25]):
            continue
        if not (_YEARS_CONTEXT.search(after) or _YEARS_BEFORE.search(before)):
            continue
        low = float(match.group("min"))
        high = float(match.group("max")) if match.group("max") else None
        if low > 40 or (high is not None and high < low):
            continue
        if best is None or low > best.min_years:
            best = YearsRequirement(low, high, match.group(0).strip())
    return best
