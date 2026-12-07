"""Form-field vocabulary shared by every tier-1 adapter (A5, ON3, ON8, BF7, BF10, S4).

* :func:`question_key` maps a field label to a canonical Q&A-bank key (``first_name``,
  ``sponsorship``, ...) or, for anything else, a stable slug of the label. The answer
  provider looks answers up by this key (BF10).
* :func:`sensitive_reason` implements the BF7 hard stops: ID numbers, street address,
  other people's details and payment data are never filled by the engine; a required
  one parks the job (S4).
"""

from __future__ import annotations

import re

from snoozehire.contracts.jobs import ParkReason

__all__ = ["CANONICAL_KEYS", "clean_label", "id_upload_reason", "question_key", "sensitive_reason"]

CANONICAL_KEYS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (key, re.compile(pattern, re.IGNORECASE))
    for key, pattern in (
        ("preferred_name", r"\bpreferred (first )?name\b"),
        ("first_name", r"\b(first|given|fore)[ -]?name\b"),
        ("last_name", r"\b(last|family)[ -]?name\b|\bsurname\b"),
        ("full_name", r"^(full |legal |your )?name$|^(full|legal) name\b"),
        ("email", r"\be-?mail\b"),
        ("phone_country_code", r"\b(phone|country) code\b|\bdialing code\b"),
        ("phone", r"\b(phone|mobile|cell|telephone|contact number)\b"),
        ("linkedin_url", r"\blinked ?in\b"),
        ("github_url", r"\bgit ?hub\b"),
        ("portfolio_url", r"\b(portfolio|website|personal (site|page)|blog)\b"),
        (
            "current_company",
            r"\bcurrent (company|employer|organi[sz]ation)\b|^(company|organi[sz]ation)$",
        ),
        ("current_title", r"\bcurrent (job )?title\b"),
        ("cover_letter", r"\bcover letter\b"),
        ("resume", r"\b(resume|résumé|cv|curriculum vitae)\b"),
        ("notice_period", r"\bnotice period\b|\bhow soon can you (join|start)\b"),
        ("current_ctc", r"\bcurrent (ctc|salary|compensation|pay)\b"),
        (
            "expected_ctc",
            r"\b(expected|desired) (ctc|salary|compensation|pay)\b|\bsalary expectation",
        ),
        ("sponsorship", r"\bsponsor"),
        (
            "work_authorization",
            r"\b(authori[sz]ed|eligible|legally (able|permitted)) to work\b|\bright to work\b|\bwork (authori[sz]ation|permit)\b",
        ),
        ("relocation", r"\brelocat"),
        ("years_experience", r"\byears of (professional |relevant |total )?(work )?experience\b"),
        ("how_heard", r"\bhow did you (hear|find|learn)\b|^source$|\breferral source\b"),
        ("previously_employed", r"\b(previously|ever) (worked|been employed)\b"),
        ("eeo_gender", r"\bgender\b"),
        ("eeo_race", r"\b(race|ethnicity)\b"),
        ("eeo_veteran", r"\bveteran\b"),
        ("eeo_disability", r"\bdisabilit"),
        ("city", r"\b(current )?(city|location)\b|\bwhere are you (based|located)\b"),
    )
)
"""Canonical Q&A keys in match order (first match wins)."""

_SENSITIVE = re.compile(
    r"\b(ssn|social security|national (id|identity|insurance)|aadhaa?r|pan (card|number|no)|"
    r"passport (number|no)|driver'?s? licen[cs]e|tax (id|identification|number)|"
    r"street address|address line|house (number|no)|door number|building number|postal code|"
    r"zip ?code|pin ?code|reference'?s? (name|e-?mail|phone|contact)|referee|emergency contact|"
    r"next of kin|maiden name|bank account|iban|routing number|sort code)\b",
    re.IGNORECASE,
)
_PAYMENT = re.compile(
    r"\b(card number|cvv|cvc|card expiry|upi (id|pin)|"
    r"(application|processing|registration|training|joining|security|assessment|placement)"
    r" (fee|deposit)|refundable deposit)\b",
    re.IGNORECASE,
)
"""Payment data or a fee: always a hard stop."""
_PAYMENT_TOPIC = re.compile(r"\b(credit card|debit card|payments?)\b", re.IGNORECASE)
"""Payment words that are also a field of work: a hard stop unless :data:`_EXPERIENCE`."""
_EXPERIENCE = re.compile(
    r"\b(experience[ds]?|worked (on|with)|familiar(ity)?|knowledge of|exposure|expertise|"
    r"proficien(t|cy))\b",
    re.IGNORECASE,
)
"""A question about the candidate's work (seen live: "Do you have backend engineering
experience building or integrating payment systems?" parked as a suspected scam)."""
_ID_UPLOAD = re.compile(
    r"\b(passport|id proof|proof of identity|identity (proof|document)|aadhaa?r|pan card|"
    r"driver'?s? licen[cs]e|government[- ]issued id|photo id|national id|visa copy)\b",
    re.IGNORECASE,
)
_TRAILING = re.compile(r"\s*(\*|✱|\(required\)|\(optional\)|required|optional)\s*$", re.IGNORECASE)
"""Required / optional markers, also Lever's heavy asterisk (U+2731)."""
_SPACE = re.compile(r"\s+")


def clean_label(label: str) -> str:
    """Collapse whitespace and drop required/optional markers."""
    text = _SPACE.sub(" ", label).strip()
    previous = None
    while previous != text:
        previous = text
        text = _TRAILING.sub("", text).strip()
    return text


def question_key(label: str) -> str:
    """Canonical Q&A key for ``label``, else a slug of it (max 80 characters)."""
    text = clean_label(label)
    for key, pattern in CANONICAL_KEYS:
        if pattern.search(text):
            return key
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return slug[:80] or "unlabelled"


def sensitive_reason(label: str) -> ParkReason | None:
    """BF7/S4 hard stop for a field label, or None for an ordinary field."""
    if _PAYMENT.search(label) or (_PAYMENT_TOPIC.search(label) and not _EXPERIENCE.search(label)):
        return ParkReason.SCAM_SUSPECTED
    if _SENSITIVE.search(label):
        return ParkReason.SENSITIVE_FIELD
    return None


def id_upload_reason(label: str) -> ParkReason | None:
    """An upload asking for an identity document needs the member's approval (S4)."""
    return ParkReason.ID_UPLOAD_APPROVAL if _ID_UPLOAD.search(label) else None
