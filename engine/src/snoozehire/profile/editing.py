"""Editing the profile, standing answers and years per skill (ON3, ON4, ON9, ON11, BF13).

Shared by the console's profile step and ``snoozehire profile edit``:

* :func:`edited_profile` applies changes to the latest profile and **re-validates the
  whole document**, so nothing half-valid is stored. Save the result only when
  :func:`profile_changed` is true: each save is a new version, the old ones are kept
  and later runs use the newest (ON11).
* Work authorization is recorded **per country** (ON4) as one :class:`AuthStatus`,
  which sets the contract's ``authorized`` / ``citizen`` / ``needs_sponsorship`` flags
  that the BF13 screening filter and the answer provider read.
* Years per skill live on the fact bank's skill facts (ON9): :func:`with_skill_years`
  sets them on skills that are already there and never adds one (C3).
* EEO answers default to "prefer not to say" (ON3); an empty answer removes the saved
  one, so the default applies again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import cast

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.errors import NotFound
from snoozehire.contracts.jobs import SalaryInterval
from snoozehire.contracts.resume import (
    FactBank,
    FactBankItem,
    FactKind,
    Profile,
    WorkAuthorization,
)

from .qa_bank import question_key
from .store import updated_fact

__all__ = [
    "AUTH_LABELS",
    "EEO_KEYS",
    "GDPR_KEY",
    "MAX_SKILL_YEARS",
    "AuthStatus",
    "answer_key",
    "auth_status",
    "authorization",
    "changed_fields",
    "countries_without_authorization",
    "edited_profile",
    "fact_bank_changed",
    "parse_pay",
    "parse_work_auth",
    "pay_from",
    "profile_changed",
    "skill_facts",
    "skill_years",
    "with_answers",
    "with_skill_years",
]

MAX_SKILL_YEARS = 60.0
"""Upper bound for years with one skill: anything above is a typo."""

EEO_KEYS: tuple[tuple[str, str], ...] = (
    ("eeo_default", "Any other voluntary EEO question"),
    ("eeo_gender", "Gender"),
    ("eeo_race", "Race"),
    ("eeo_ethnicity", "Ethnicity"),
    ("eeo_veteran", "Veteran status"),
    ("eeo_disability", "Disability"),
    ("eeo_orientation", "Sexual orientation"),
)
"""Standing-answer keys the answer provider reads for voluntary EEO questions (ON3)."""

GDPR_KEY = "gdpr_consent"
"""Standing answer to UK/EU data-processing consent checkboxes (ON4)."""

_FIXED = frozenset({"member_id", "version", "updated_at"})
_COMPARE_SKIP = frozenset({"version", "updated_at"})
_CANONICAL_KEY = re.compile(r"^[a-z0-9_]{1,80}$")


class AuthStatus(StrEnum):
    """Work authorization in one country, as the member states it (ON4, BF13)."""

    CITIZEN = "citizen"
    AUTHORIZED = "authorized"
    AUTHORIZED_NEEDS_SPONSORSHIP = "authorized_needs_sponsorship"
    NEEDS_SPONSORSHIP = "needs_sponsorship"
    NOT_AUTHORIZED = "not_authorized"


AUTH_LABELS: dict[AuthStatus, str] = {
    AuthStatus.CITIZEN: "Citizen",
    AuthStatus.AUTHORIZED: "Authorized to work, no sponsorship needed",
    AuthStatus.AUTHORIZED_NEEDS_SPONSORSHIP: "Authorized now, but a new employer must sponsor",
    AuthStatus.NEEDS_SPONSORSHIP: "Needs visa sponsorship",
    AuthStatus.NOT_AUTHORIZED: "Not authorized (skip jobs there)",
}
"""What each status means, in the member's words (console and CLI help)."""

_AUTHORIZED = frozenset(
    {AuthStatus.CITIZEN, AuthStatus.AUTHORIZED, AuthStatus.AUTHORIZED_NEEDS_SPONSORSHIP}
)
_SPONSORSHIP = frozenset({AuthStatus.AUTHORIZED_NEEDS_SPONSORSHIP, AuthStatus.NEEDS_SPONSORSHIP})


def authorization(country: str, status: AuthStatus, *, notes: str = "") -> WorkAuthorization:
    """The contract record for ``status`` in ``country`` (validated: a two-letter code)."""
    return WorkAuthorization(
        country=country.strip().upper(),
        citizen=status is AuthStatus.CITIZEN,
        authorized=status in _AUTHORIZED,
        needs_sponsorship=status in _SPONSORSHIP,
        notes=notes,
    )


def auth_status(auth: WorkAuthorization) -> AuthStatus:
    """The status a stored record shows as (the inverse of :func:`authorization`)."""
    if auth.citizen:
        return AuthStatus.CITIZEN
    if auth.authorized:
        return (
            AuthStatus.AUTHORIZED_NEEDS_SPONSORSHIP
            if auth.needs_sponsorship
            else AuthStatus.AUTHORIZED
        )
    return AuthStatus.NEEDS_SPONSORSHIP if auth.needs_sponsorship else AuthStatus.NOT_AUTHORIZED


def parse_work_auth(spec: str) -> tuple[str, AuthStatus | None]:
    """``"IN=citizen"`` -> ``("IN", CITIZEN)``; ``"US=clear"`` -> ``("US", None)``.

    Raises ``ValueError`` with a readable message."""
    country, sep, raw = spec.partition("=")
    code = country.strip().upper()
    if not sep or not re.fullmatch(r"[A-Z]{2}", code):
        msg = f"work authorization {spec!r}: use COUNTRY=STATUS, e.g. IN=citizen"
        raise ValueError(msg)
    value = raw.strip().lower()
    if value == "clear":
        return code, None
    try:
        return code, AuthStatus(value)
    except ValueError:
        choices = ", ".join(s.value for s in AuthStatus)
        msg = f"work authorization {spec!r}: STATUS is one of {choices} or clear"
        raise ValueError(msg) from None


def pay_from(amount: str, currency: str, interval: str, *, label: str) -> dict[str, object] | None:
    """A ``Salary`` document from form-like parts; None when ``amount`` is empty.

    Raises ``ValueError`` naming ``label`` when the amount is not a number or the
    currency is missing (the model then checks the rest)."""
    text = amount.replace(",", "").replace("_", "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        msg = f"{label}: the amount must be a number"
        raise ValueError(msg) from None
    if value < 0:
        msg = f"{label}: the amount cannot be negative"
        raise ValueError(msg)
    code = currency.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        msg = f"{label}: give the three-letter currency, e.g. INR, USD or EUR"
        raise ValueError(msg)
    period = interval.strip().lower() or SalaryInterval.YEAR.value
    if period not in {i.value for i in SalaryInterval}:
        choices = ", ".join(i.value for i in SalaryInterval)
        msg = f"{label}: the interval is one of {choices}"
        raise ValueError(msg)
    return {"min_amount": value, "currency": code, "interval": period}


def parse_pay(spec: str, *, label: str) -> dict[str, object] | None:
    """``"1800000 INR year"`` (spaces or colons) -> a ``Salary`` document; ``"clear"``
    -> None."""
    if spec.strip().lower() == "clear":
        return None
    parts = [p for p in re.split(r"[\s:]+", spec.strip()) if p]
    if len(parts) not in {2, 3}:
        msg = f"{label}: use 'AMOUNT CURRENCY [INTERVAL]', e.g. '1800000 INR year'"
        raise ValueError(msg)
    interval = parts[2] if len(parts) == 3 else ""
    result = pay_from(parts[0], parts[1], interval, label=label)
    if result is None:
        msg = f"{label}: the amount is missing"
        raise ValueError(msg)
    return result


def answer_key(key: str) -> str:
    """The standing-answer key for ``key``: a canonical key (``eeo_gender``,
    ``notice_period``) as given, a question's text normalised like the Q&A bank."""
    stripped = key.strip()
    return stripped if _CANONICAL_KEY.fullmatch(stripped) else question_key(stripped)


def with_answers(answers: Mapping[str, str], updates: Mapping[str, str | None]) -> dict[str, str]:
    """``answers`` with ``updates`` applied: a value sets, None or empty removes."""
    out = dict(answers)
    for key, value in updates.items():
        text = (value or "").strip()
        if text:
            out[key] = text
        else:
            out.pop(key, None)
    return out


def edited_profile(
    current: Profile | None, member_id: MemberId, changes: Mapping[str, object]
) -> Profile:
    """``current`` (or a new profile) with ``changes`` applied, validated as a whole.

    A ``contact`` mapping is merged into the current contact details; every other field
    is replaced. ``member_id``, ``version`` and ``updated_at`` are never taken from
    ``changes``. Raises :class:`pydantic.ValidationError`."""
    base: dict[str, object] = current.model_dump() if current is not None else {}
    merged = dict(base)
    for key, value in changes.items():
        if key in _FIXED:
            continue
        old = merged.get(key)
        if key == "contact" and isinstance(value, Mapping) and isinstance(old, Mapping):
            merged[key] = {
                **cast("Mapping[str, object]", old),
                **cast("Mapping[str, object]", value),
            }
        else:
            merged[key] = value
    merged["member_id"] = member_id
    merged["version"] = current.version if current is not None else 1
    return Profile.model_validate(merged)


def changed_fields(before: Profile | None, after: Profile) -> list[str]:
    """Top-level fields that differ (names only, never values: they go to the audit)."""
    old = before.model_dump(exclude=set(_COMPARE_SKIP)) if before is not None else {}
    new = after.model_dump(exclude=set(_COMPARE_SKIP))
    return sorted(k for k in new if k != "member_id" and old.get(k) != new[k])


def profile_changed(before: Profile | None, after: Profile) -> bool:
    """True when ``after`` should be saved as a new version (ON11)."""
    return before is None or bool(changed_fields(before, after))


def skill_facts(bank: FactBank | None) -> list[FactBankItem]:
    """The bank's skill facts in order (empty without a bank)."""
    return [] if bank is None else [i for i in bank.items if i.kind is FactKind.SKILL]


def skill_years(bank: FactBank | None) -> dict[str, float | None]:
    """Skill name -> recorded years of use (ON9)."""
    return {i.text: i.years for i in skill_facts(bank)}


def with_skill_years(bank: FactBank, years: Mapping[str, float | None]) -> FactBank:
    """``bank`` with years of use set on existing skill facts (ON9, ON11).

    Keys are a skill fact's ID or its name (case-insensitive). Raises
    :class:`~snoozehire.contracts.errors.NotFound` for a skill the bank does not have
    (years never add a skill, C3) and ``ValueError`` for an impossible number."""
    skills = skill_facts(bank)
    names = {i.id: i.text for i in skills}
    by_name = {i.text.strip().casefold(): i.id for i in skills}
    out = bank
    for key, value in years.items():
        fact_id = key if key in names else by_name.get(key.strip().casefold())
        if fact_id is None:
            msg = f"{key!r} is not a skill in your fact bank; years go only on skills from your resume"
            raise NotFound(msg)
        if value is not None and not 0 <= value <= MAX_SKILL_YEARS:
            msg = f"Years with {names[fact_id]} must be between 0 and {MAX_SKILL_YEARS:g}."
            raise ValueError(msg)
        out = updated_fact(out, fact_id, years=value)
    return out


def fact_bank_changed(before: FactBank, after: FactBank) -> bool:
    """True when the facts differ (a new fact-bank version is due, ON11)."""
    return before.items != after.items


def countries_without_authorization(profile: Profile | None, countries: Sequence[str]) -> list[str]:
    """Target countries with no recorded work authorization: jobs there are skipped."""
    recorded: set[str] = (
        {w.country for w in profile.work_authorization} if profile is not None else set()
    )
    return [c for c in dict.fromkeys(c.upper() for c in countries) if c not in recorded]
