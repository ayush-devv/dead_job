"""The profile and standing-answers form (ON3, ON4, ON9, ON11, BF13).

The setup wizard's ``profile`` step, which also serves as the place to edit the
profile later (settings links to it). It holds:

* contact details and links (ON3);
* work authorization **per country** (ON4, BF13): one row per country already
  recorded and per target country from the locations step, plus a blank row;
* notice period, current and expected pay, relocation and preferred cities (ON3);
* years per skill, set on the fact bank's existing skill facts (ON9);
* the voluntary EEO answers, "prefer not to say" by default, and the UK/EU data
  consent answer (ON3, ON4).

:func:`stored_values` turns the saved profile into form values and
:func:`parse_profile_form` turns a submitted form into a validated
:class:`ProfileEdit`. The route saves a new profile version only when something
changed, and a new fact-bank version only when a skill's years changed (ON11). Only
field names are audited, never values.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import EmailStr, TypeAdapter, ValidationError
from starlette.datastructures import FormData

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import NotFound
from snoozehire.contracts.jobs import Salary
from snoozehire.contracts.resume import FactBank, Profile, WorkAuthorization
from snoozehire.profile.country_packs import EEO_DEFAULT, currency_for
from snoozehire.profile.editing import (
    AUTH_LABELS,
    EEO_KEYS,
    GDPR_KEY,
    AuthStatus,
    auth_status,
    authorization,
    changed_fields,
    countries_without_authorization,
    edited_profile,
    fact_bank_changed,
    pay_from,
    skill_facts,
    with_answers,
    with_skill_years,
)

from .web import config_errors, form_bool, form_str, split_list

__all__ = [
    "AuthRow",
    "ProfileEdit",
    "ProfileFormError",
    "parse_profile_form",
    "profile_context",
    "stored_values",
    "submitted_values",
]

_ROW = re.compile(r"^wa-(\d{1,2})-country$")
_MAX_ROWS = 30
_LINKS: tuple[tuple[str, str], ...] = (
    ("linkedin", "LinkedIn"),
    ("github", "GitHub"),
    ("portfolio", "Portfolio or website"),
)
_PAY: tuple[tuple[str, str], ...] = (
    ("current_pay", "Current pay"),
    ("expected_pay", "Expected pay"),
)
_GDPR_CHOICES = ("", "Yes", "No")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_EMAIL: TypeAdapter[EmailStr] = TypeAdapter(EmailStr)


class ProfileFormError(Exception):
    """The form has problems; ``errors`` are shown on the page and nothing is saved."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True, slots=True)
class AuthRow:
    """One work-authorization row of the form."""

    index: int
    country: str
    status: str


@dataclass(frozen=True, slots=True)
class ProfileEdit:
    """A validated edit: the new profile, the changed field names and the new fact bank
    (None when no skill's years changed)."""

    profile: Profile
    fields: list[str]
    fact_bank: FactBank | None


def _number(value: float) -> str:
    return str(int(value)) if value.is_integer() else f"{value:g}"


def _pay_values(
    values: dict[str, str], name: str, salary: Salary | None, default_currency: str
) -> None:
    amount = None if salary is None else salary.min_amount or salary.max_amount
    values[f"{name}.amount"] = "" if amount is None else _number(amount)
    values[f"{name}.currency"] = salary.currency if salary is not None else default_currency
    values[f"{name}.interval"] = salary.interval.value if salary is not None else "year"


def stored_values(
    profile: Profile | None, bank: FactBank | None, config: SnoozeHireConfig
) -> dict[str, str]:
    """Form values for the saved profile (or sensible blanks before there is one)."""
    contact = profile.contact if profile is not None else None
    countries = [c.upper() for c in config.locations.countries]
    values: dict[str, str] = {
        "contact.full_name": contact.full_name if contact else "",
        "contact.email": str(contact.email) if contact else str(config.mail.address or ""),
        "contact.phone": (contact.phone or "") if contact else "",
        "contact.city": (contact.city or "") if contact else "",
        "contact.country": (contact.country or "") if contact else (countries[:1] or [""])[0],
    }
    links = contact.links if contact else {}
    for key, _ in _LINKS:
        values[f"link.{key}"] = links.get(key, "")
    rows: dict[str, str] = {}
    for auth in profile.work_authorization if profile else []:
        rows.setdefault(auth.country, auth_status(auth).value)
    for code in [*countries, *([contact.country] if contact and contact.country else [])]:
        rows.setdefault(code, "")
    for index, (code, status) in enumerate(rows.items()):
        values[f"wa-{index}-country"] = code
        values[f"wa-{index}-status"] = status
    notice = profile.notice_period_days if profile else None
    values["notice_period_days"] = "" if notice is None else str(notice)
    floor = config.screening.pay_floor
    country = (contact.country if contact else None) or (countries[:1] or [None])[0]
    default_currency = (floor.currency if floor else None) or currency_for(country) or ""
    for name, _ in _PAY:
        _pay_values(values, name, getattr(profile, name) if profile else None, default_currency)
    values["willing_to_relocate"] = "on" if profile and profile.willing_to_relocate else ""
    cities = profile.preferred_cities if profile and profile.preferred_cities else []
    values["preferred_cities"] = ", ".join(cities or config.locations.cities)
    answers = profile.standing_answers if profile else {}
    for key, _ in EEO_KEYS:
        values[f"answer.{key}"] = answers.get(key, EEO_DEFAULT if key == "eeo_default" else "")
    values[f"answer.{GDPR_KEY}"] = answers.get(GDPR_KEY, "")
    for item in skill_facts(bank):
        values[f"skill-{item.id}"] = "" if item.years is None else _number(item.years)
    return values


def submitted_values(form: FormData) -> dict[str, str]:
    """The submitted text fields, to show the member's input again after an error."""
    return {k: v.strip()[:2000] for k, v in form.multi_items() if isinstance(v, str)}


def auth_rows(values: Mapping[str, str], *, blank: bool = True) -> list[AuthRow]:
    """The work-authorization rows in ``values``; ``blank`` adds an empty one to fill."""
    found = (_ROW.fullmatch(k) for k in values)
    indices = sorted({int(m.group(1)) for m in found if m})[:_MAX_ROWS]
    rows = [
        AuthRow(i, values.get(f"wa-{i}-country", ""), values.get(f"wa-{i}-status", ""))
        for i in indices
    ]
    if blank and (not rows or rows[-1].country or rows[-1].status):
        rows.append(AuthRow(max(indices, default=-1) + 1, "", ""))
    return rows


def profile_context(
    values: Mapping[str, str],
    *,
    profile: Profile | None,
    bank: FactBank | None,
    config: SnoozeHireConfig,
) -> dict[str, object]:
    """What ``setup/profile.html`` renders."""
    return {
        "values": values,
        "rows": auth_rows(values),
        "auth_statuses": [(s.value, AUTH_LABELS[s]) for s in AuthStatus],
        "links": _LINKS,
        "pays": _PAY,
        "eeo_keys": EEO_KEYS,
        "eeo_default": EEO_DEFAULT,
        "gdpr_key": GDPR_KEY,
        "gdpr_choices": _GDPR_CHOICES,
        "skills": [(i.id, i.text) for i in skill_facts(bank)],
        "profile": profile,
        "missing_countries": countries_without_authorization(profile, config.locations.countries),
    }


# --------------------------------------------------------------------------- parsing


def _contact(form: FormData, current: Profile | None, errors: list[str]) -> dict[str, object]:
    name = form_str(form, "contact.full_name", limit=200)
    email = form_str(form, "contact.email", limit=254)
    country = form_str(form, "contact.country", limit=10).upper()
    if not name:
        errors.append("Enter your full name.")
    try:
        _EMAIL.validate_python(email)
    except ValidationError:
        errors.append("Enter a valid email address.")
    if country and not re.fullmatch(r"[A-Z]{2}", country):
        errors.append("Your country is a two-letter code, e.g. IN, US or GB.")
    links = dict(current.contact.links) if current is not None else {}
    for key, label in _LINKS:
        url = form_str(form, f"link.{key}", limit=500)
        if not url:
            links.pop(key, None)
        elif any(c.isspace() for c in url) or (
            _SCHEME.match(url) and not url.lower().startswith(("http://", "https://"))
        ):
            errors.append(f"{label}: enter a web address such as https://example.com/you.")
        else:
            links[key] = url
    return {
        "full_name": name,
        "email": email,
        "phone": form_str(form, "contact.phone", limit=40) or None,
        "city": form_str(form, "contact.city", limit=100) or None,
        "country": country or None,
        "links": links,
    }


def _authorizations(
    form: FormData, current: Profile | None, errors: list[str]
) -> list[WorkAuthorization]:
    notes = {w.country: w.notes for w in current.work_authorization} if current else {}
    rows = auth_rows(submitted_values(form), blank=False)
    out: list[WorkAuthorization] = []
    for row in rows:
        code = row.country.strip().upper()[:10]
        if not row.status:
            continue  # "not answered": nothing is recorded for that country
        if not code:
            errors.append("Choose the country for each work authorization you set.")
            continue
        if not re.fullmatch(r"[A-Z]{2}", code):
            errors.append(f"Work authorization: {code} is not a two-letter country code.")
            continue
        if any(w.country == code for w in out):
            errors.append(f"Work authorization for {code} is listed twice.")
            continue
        try:
            status = AuthStatus(row.status)
        except ValueError:
            errors.append(f"Work authorization for {code}: choose one of the listed answers.")
            continue
        out.append(authorization(code, status, notes=notes.get(code, "")))
    return out


def _notice(form: FormData, errors: list[str]) -> int | None:
    raw = form_str(form, "notice_period_days", limit=10)
    if not raw:
        return None
    if not raw.isdigit() or int(raw) > 365:
        errors.append("Notice period: a whole number of days from 0 to 365.")
        return None
    return int(raw)


def _pays(form: FormData, errors: list[str]) -> dict[str, object]:
    out: dict[str, object] = {}
    for name, label in _PAY:
        try:
            out[name] = pay_from(
                form_str(form, f"{name}.amount", limit=40),
                form_str(form, f"{name}.currency", limit=10),
                form_str(form, f"{name}.interval", limit=20),
                label=label,
            )
        except ValueError as exc:
            errors.append(str(exc))
    return out


def _answers(form: FormData, current: Profile | None, errors: list[str]) -> dict[str, str]:
    updates: dict[str, str | None] = {
        key: form_str(form, f"answer.{key}", limit=100) for key, _ in EEO_KEYS
    }
    gdpr = form_str(form, f"answer.{GDPR_KEY}", limit=10)
    if gdpr not in _GDPR_CHOICES:
        errors.append("Data-processing consent: choose Yes, No or ask me each time.")
    else:
        updates[GDPR_KEY] = gdpr
    return with_answers(current.standing_answers if current else {}, updates)


def _skill_years(form: FormData, bank: FactBank | None, errors: list[str]) -> FactBank | None:
    """The bank with the submitted years; a skill missing from the form is unchanged."""
    if bank is None:
        return None
    changes: dict[str, float | None] = {}
    for item in skill_facts(bank):
        raw = form.get(f"skill-{item.id}")
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        try:
            years = float(text) if text else None
        except ValueError:
            errors.append(f"Years with {item.text}: enter a number, or leave it empty.")
            continue
        if years != item.years:
            changes[item.id] = years
    try:
        return with_skill_years(bank, changes)
    except (NotFound, ValueError) as exc:
        errors.append(str(exc))
        return None


def parse_profile_form(
    form: FormData, *, member_id: MemberId, current: Profile | None, bank: FactBank | None
) -> ProfileEdit:
    """The validated edit for a submitted form; raises :class:`ProfileFormError`."""
    errors: list[str] = []
    changes: dict[str, object] = {
        "contact": _contact(form, current, errors),
        "work_authorization": [a.model_dump() for a in _authorizations(form, current, errors)],
        "notice_period_days": _notice(form, errors),
        **_pays(form, errors),
        "willing_to_relocate": form_bool(form, "willing_to_relocate"),
        "preferred_cities": split_list(form_str(form, "preferred_cities")),
        "standing_answers": _answers(form, current, errors),
    }
    new_bank = _skill_years(form, bank, errors)
    if errors:
        raise ProfileFormError(errors)
    try:
        profile = edited_profile(current, member_id, changes)
    except ValidationError as exc:
        raise ProfileFormError(config_errors(exc)) from None
    changed_bank = (
        new_bank
        if bank is not None and new_bank is not None and fact_bank_changed(bank, new_bank)
        else None
    )
    return ProfileEdit(
        profile=profile, fields=changed_fields(current, profile), fact_bank=changed_bank
    )
