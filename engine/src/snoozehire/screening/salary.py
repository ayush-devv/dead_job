"""Salary parsing and the pay-floor rule (BF17, A4, G1).

:func:`parse_salary` reads a pay figure from free text ("$120,000 - $150,000 a year",
"25-35 LPA", "INR 18,00,000 per annum", "EUR 60k-75k", "$60/hr") and returns a
:class:`~snoozehire.contracts.jobs.Salary` with its source, interval and currency, so
:func:`check_pay_floor` can compare annualised figures. Figures in different currencies
are never compared: there is no exchange-rate data offline, so the rule passes them and
says why.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from snoozehire.contracts.jobs import Salary, SalaryInterval, SalarySource

__all__ = [
    "PayFloorCheck",
    "check_pay_floor",
    "parse_salary",
]

_CURRENCY_TOKENS: dict[str, str] = {
    "us$": "USD",
    "usd": "USD",
    "$": "USD",
    "₹": "INR",
    "rs.": "INR",
    "rs": "INR",
    "inr": "INR",
    "€": "EUR",
    "eur": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "c$": "CAD",
    "ca$": "CAD",
    "cad": "CAD",
    "a$": "AUD",
    "au$": "AUD",
    "aud": "AUD",
    "s$": "SGD",
    "sgd": "SGD",
    "chf": "CHF",
    "aed": "AED",
    "jpy": "JPY",
    "¥": "JPY",
}
_DOLLAR_BY_COUNTRY = {"CA": "CAD", "AU": "AUD", "SG": "SGD", "NZ": "NZD", "HK": "HKD"}

_CUR = r"(?:us\$|ca\$|au\$|c\$|a\$|s\$|usd|inr|eur|gbp|cad|aud|sgd|chf|aed|jpy|rs\.?|\$|₹|€|£|¥)"
_NUM = r"\d{1,3}(?:[,\u00a0]\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_MULT = r"(?:k|thousand|m|mn|million|l|lakh|lakhs|lac|lacs|lpa|cr|crore|crores)"


def _amount(name: str) -> str:
    return rf"(?P<{name}cur>{_CUR})?\s*(?P<{name}num>{_NUM})\s*(?P<{name}mult>{_MULT})?\b"


_RANGE = re.compile(
    _amount("a")
    + r"(?:\s*(?:-|\u2013|\u2014|to)\s*"
    + _amount("b")
    + r")?"
    + r"(?P<tail>[^\n]{0,30})",
    re.IGNORECASE,
)
_INTERVALS: tuple[tuple[re.Pattern[str], SalaryInterval], ...] = (
    (re.compile(r"\b(?:per hour|an hour|/\s*hr|/\s*hour|hourly|ph)\b", re.I), SalaryInterval.HOUR),
    (re.compile(r"\b(?:per day|a day|/\s*day|daily)\b", re.I), SalaryInterval.DAY),
    (re.compile(r"\b(?:per week|a week|/\s*wk|/\s*week|weekly)\b", re.I), SalaryInterval.WEEK),
    (
        re.compile(r"\b(?:per month|a month|/\s*mo(?:nth)?|monthly|pm|p\.m\.)", re.I),
        SalaryInterval.MONTH,
    ),
    (
        re.compile(
            r"\b(?:per year|a year|/\s*yr|/\s*year|yearly|annually|annual|per annum|p\.a\.|pa|"
            r"lpa|ctc)\b",
            re.I,
        ),
        SalaryInterval.YEAR,
    ),
)
_SALARY_WORDS = re.compile(
    r"\b(?:salary|salaries|compensation|pay|pay range|base|ctc|package|remuneration|stipend|"
    r"wage|ote|lpa)\b",
    re.I,
)
_MULTIPLIERS: dict[str, float] = {
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "mn": 1e6,
    "million": 1e6,
    "l": 1e5,
    "lakh": 1e5,
    "lakhs": 1e5,
    "lac": 1e5,
    "lacs": 1e5,
    "lpa": 1e5,
    "cr": 1e7,
    "crore": 1e7,
    "crores": 1e7,
}
_LAKH_UNITS = frozenset({"l", "lakh", "lakhs", "lac", "lacs", "lpa", "cr", "crore", "crores"})


def _number(text: str) -> float:
    return float(re.sub(r"[,\u00a0]", "", text))


def _currency(symbol: str | None, country: str | None) -> str | None:
    if not symbol:
        return None
    code = _CURRENCY_TOKENS.get(symbol.lower().replace(" ", ""))
    if code == "USD" and symbol == "$" and country in _DOLLAR_BY_COUNTRY:
        return _DOLLAR_BY_COUNTRY[country]
    return code


def _interval(text: str) -> SalaryInterval | None:
    for pattern, interval in _INTERVALS:
        if pattern.search(text):
            return interval
    return None


def parse_salary(
    text: str,
    *,
    country: str | None = None,
    default_currency: str | None = None,
    source: SalarySource = SalarySource.DESCRIPTION,
) -> Salary | None:
    """Parse the first credible pay figure in ``text`` (BF17).

    A figure counts when it has a currency (or lakh/crore units, which imply INR, or a
    ``default_currency``) and either a range, a pay interval or a salary word nearby,
    so "$5M funding" or "3+ years" are not mistaken for pay. Returns None when nothing
    credible is found.
    """
    for match in _RANGE.finditer(text):
        found = _from_match(match, text, country, default_currency, source)
        if found is not None:
            return found
    return None


def _from_match(
    match: re.Match[str],
    text: str,
    country: str | None,
    default_currency: str | None,
    source: SalarySource,
) -> Salary | None:
    units = {(match.group("amult") or "").lower(), (match.group("bmult") or "").lower()} - {""}
    lakh = bool(units & _LAKH_UNITS)
    currency = (
        _currency(match.group("acur"), country)
        or _currency(match.group("bcur"), country)
        or ("INR" if lakh else None)
        or default_currency
    )
    if currency is None:
        return None
    start = max(0, match.start() - 60)
    window = text[start : match.end() + 30]
    is_range = match.group("bnum") is not None
    interval = _interval(match.group("tail") or "") or _interval(window)
    if not (is_range or interval or _SALARY_WORDS.search(window) or lakh):
        return None
    if lakh and interval is None:
        interval = SalaryInterval.YEAR
    low = _scaled(match.group("anum"), match.group("amult") or match.group("bmult"))
    high = _scaled(match.group("bnum"), match.group("bmult")) if is_range else None
    if low is None or low <= 0:
        return None
    if high is not None and high < low:
        low, high = high, low
    return Salary(
        min_amount=low,
        max_amount=high if high is not None else low,
        currency=currency,
        interval=interval or SalaryInterval.YEAR,
        source=source,
    )


def _scaled(number: str | None, multiplier: str | None) -> float | None:
    if number is None:
        return None
    value = _number(number)
    if multiplier:
        value *= _MULTIPLIERS.get(multiplier.lower(), 1.0)
    return value


@dataclass(frozen=True, slots=True)
class PayFloorCheck:
    """Result of :func:`check_pay_floor`. ``ok`` False means skip (A4)."""

    ok: bool
    detail: str
    compared: bool


def check_pay_floor(salary: Salary | None, floor: Salary | None) -> PayFloorCheck:
    """Skip a job whose best annual pay is below the member's floor (A4, BF17).

    The job's maximum (or minimum when only that is known) is compared with the floor's
    minimum (or maximum), both annualised. Unknown pay or a different currency passes.
    """
    if floor is None:
        return PayFloorCheck(True, "no pay floor set", False)
    if salary is None:
        return PayFloorCheck(True, "salary not stated", False)
    if salary.currency != floor.currency:
        return PayFloorCheck(
            True,
            f"salary in {salary.currency}, floor in {floor.currency}: not compared",
            False,
        )
    job_low, job_high = salary.annualized()
    floor_low, floor_high = floor.annualized()
    job_best = job_high if job_high is not None else job_low
    floor_value = floor_low if floor_low is not None else floor_high
    if job_best is None or floor_value is None:  # pragma: no cover - Salary needs one amount
        return PayFloorCheck(True, "salary incomplete", False)
    if job_best < floor_value:
        return PayFloorCheck(
            False,
            f"pays up to {job_best:,.0f} {salary.currency}/year, below the floor of "
            f"{floor_value:,.0f} {floor.currency}/year",
            True,
        )
    return PayFloorCheck(
        True, f"pays up to {job_best:,.0f} {salary.currency}/year, meets the floor", True
    )
