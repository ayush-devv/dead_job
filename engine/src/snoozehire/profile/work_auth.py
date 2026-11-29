"""Work-authorisation answering and filtering, per country (BF13, ON4, A4).

Questions are classified in a fixed order: **sponsorship first**, then authorisation,
then citizenship. Order matters: "Are you authorised to work in the US without
sponsorship?" mentions both, and must be answered from the sponsorship record. The
country comes from the question text when it names one, else from the job.

Answers come only from the member's per-country record
(:meth:`~snoozehire.contracts.resume.Profile.authorization_for`); with no record the
result is None and the job is parked (BF11). The same records drive the hard filter
:func:`eligible` used by screening (A4).
"""

from __future__ import annotations

import re
from enum import StrEnum

from snoozehire.contracts.resume import Profile

__all__ = ["AuthQuestion", "answer_authorization", "classify", "country_in", "eligible"]


class AuthQuestion(StrEnum):
    """The three work-authorisation question types, in answering order (BF13)."""

    SPONSORSHIP = "sponsorship"
    AUTHORIZED = "authorized"
    CITIZENSHIP = "citizenship"


_PHRASES: tuple[tuple[AuthQuestion, re.Pattern[str]], ...] = (
    (
        AuthQuestion.SPONSORSHIP,
        re.compile(
            r"\b(sponsor(ship|ed|ing)?|visa|h-?1b|work permit sponsorship|immigration support|"
            r"tier 2|skilled worker visa|blue card)\b",
            re.I,
        ),
    ),
    (
        AuthQuestion.AUTHORIZED,
        re.compile(
            r"\b(authori[sz]ed|authori[sz]ation|eligible to work|eligibility to work|right to work|"
            r"legally (permitted|allowed|able) to work|permission to work|work permit|"
            r"permitted to work|allowed to work|share code)\b",
            re.I,
        ),
    ),
    (
        AuthQuestion.CITIZENSHIP,
        re.compile(
            r"\b(citizen(ship)?|nationality|national of|permanent resident|green card)\b", re.I
        ),
    ),
)
_NEGATED_SPONSORSHIP = re.compile(
    r"\b(without|no need (for|of)|not (need|require))\b[^?.]*\bsponsor", re.I
)

_COUNTRIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("US", re.compile(r"(?i:\b(united states|u\.s\.a?\.?|usa|america)\b)|\bUS\b")),
    (
        "GB",
        re.compile(
            r"\b(united kingdom|u\.k\.|great britain|britain|england|scotland|wales)\b|\bUK\b", re.I
        ),
    ),
    ("IN", re.compile(r"\bindia\b", re.I)),
    ("CA", re.compile(r"\bcanada\b", re.I)),
    ("DE", re.compile(r"\bgermany\b", re.I)),
    ("NL", re.compile(r"\bnetherlands\b", re.I)),
    ("IE", re.compile(r"\bireland\b", re.I)),
    ("FR", re.compile(r"\bfrance\b", re.I)),
    ("SG", re.compile(r"\bsingapore\b", re.I)),
    ("AU", re.compile(r"\baustralia\b", re.I)),
)


def classify(question: str) -> AuthQuestion | None:
    """The question type, checked in BF13 order (sponsorship first)."""
    for kind, pattern in _PHRASES:
        if pattern.search(question):
            return kind
    return None


def country_in(question: str) -> str | None:
    """The ISO country code the question names, if any."""
    for code, pattern in _COUNTRIES:
        if pattern.search(question):
            return code
    return None


def answer_authorization(profile: Profile, question: str, country: str | None) -> bool | None:
    """Yes/no answer to a work-authorisation question, or None to park (BF11, BF13).

    ``True`` means "Yes" to the question as asked: a sponsorship question phrased as
    "without sponsorship" is answered as the inverse of ``needs_sponsorship``.
    """
    kind = classify(question)
    if kind is None:
        return None
    code = country_in(question) or country
    if code is None:
        return None
    record = profile.authorization_for(code)
    if record is None:
        return None
    if kind is AuthQuestion.SPONSORSHIP:
        if _NEGATED_SPONSORSHIP.search(question):
            return record.authorized and not record.needs_sponsorship
        return record.needs_sponsorship
    if kind is AuthQuestion.AUTHORIZED:
        return record.authorized
    return record.citizen


def eligible(
    profile: Profile, country: str, *, sponsorship_offered: bool | None = None
) -> bool | None:
    """Hard filter for screening (A4, BF13): True when the member can take a job in
    ``country``; None when there is no record (park and ask)."""
    record = profile.authorization_for(country)
    if record is None:
        return None
    if record.authorized and not record.needs_sponsorship:
        return True
    return bool(record.needs_sponsorship and sponsorship_offered)
