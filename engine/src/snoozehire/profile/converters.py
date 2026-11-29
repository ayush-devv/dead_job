"""Answer unit converters (BF12, ON4): lakhs and crores, pay intervals, notice periods
and currencies.

Conventions (documented so answers are predictable):

* 1 lakh = 100,000 and 1 crore = 10,000,000 (Indian numbering); "LPA" = lakhs per annum.
* Pay intervals: 2080 hours, 260 days, 52 weeks or 12 months per year (same as
  :meth:`~snoozehire.contracts.jobs.Salary.annualized`).
* Notice periods: 7 days per week and **30 days per month**.
* Currencies convert only with a rate table the member or config supplies. There are
  no built-in rates and no network lookups: without a rate the converter returns None
  and the caller parks the question instead of guessing (BF11).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass

from snoozehire.contracts.jobs import Salary, SalaryInterval

__all__ = [
    "CRORE",
    "DAYS_PER_MONTH",
    "LAKH",
    "CurrencyConverter",
    "Money",
    "annual_to_interval",
    "days_to_months",
    "days_to_weeks",
    "format_lakhs",
    "from_lakhs",
    "interval_to_annual",
    "months_to_days",
    "parse_money",
    "to_lakhs",
    "weeks_to_days",
]

LAKH = 100_000.0
CRORE = 10_000_000.0
DAYS_PER_MONTH = 30
_PER_YEAR: dict[SalaryInterval, float] = {
    SalaryInterval.HOUR: 2080.0,
    SalaryInterval.DAY: 260.0,
    SalaryInterval.WEEK: 52.0,
    SalaryInterval.MONTH: 12.0,
    SalaryInterval.YEAR: 1.0,
}


def to_lakhs(amount: float) -> float:
    """``1_200_000`` -> ``12.0``."""
    return amount / LAKH


def from_lakhs(lakhs: float) -> float:
    """``12.5`` -> ``1_250_000.0``."""
    return lakhs * LAKH


def format_lakhs(amount: float) -> str:
    """``1_250_000`` -> ``"12.5"`` (trailing zeros dropped)."""
    return f"{to_lakhs(amount):.2f}".rstrip("0").rstrip(".")


def interval_to_annual(amount: float, interval: SalaryInterval) -> float:
    """Pay per ``interval`` -> pay per year."""
    return amount * _PER_YEAR[interval]


def annual_to_interval(amount: float, interval: SalaryInterval) -> float:
    """Pay per year -> pay per ``interval``."""
    return amount / _PER_YEAR[interval]


def days_to_weeks(days: int) -> float:
    """Notice days -> weeks (7 days per week)."""
    return days / 7


def days_to_months(days: int) -> float:
    """Notice days -> months (30 days per month)."""
    return days / DAYS_PER_MONTH


def weeks_to_days(weeks: float) -> int:
    """Weeks -> days, rounded up."""
    return math.ceil(weeks * 7)


def months_to_days(months: float) -> int:
    """Months -> days (30 per month), rounded up."""
    return math.ceil(months * DAYS_PER_MONTH)


@dataclass(frozen=True, slots=True)
class Money:
    """A parsed amount: value in ``currency`` per ``interval``."""

    amount: float
    currency: str | None
    interval: SalaryInterval = SalaryInterval.YEAR

    def annual(self) -> float:
        """The yearly amount."""
        return interval_to_annual(self.amount, self.interval)


_SYMBOLS = {
    "\u20b9": "INR",
    "rs": "INR",
    "inr": "INR",
    "$": "USD",
    "usd": "USD",
    "\u00a3": "GBP",
    "gbp": "GBP",
    "\u20ac": "EUR",
    "eur": "EUR",
    "cad": "CAD",
    "aud": "AUD",
    "sgd": "SGD",
}
_MONEY = re.compile(
    r"(?P<cur>\u20b9|rs\.?|inr|\$|usd|\u00a3|gbp|\u20ac|eur|cad|aud|sgd)?\s*"
    r"(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>lpa|lakhs?|lacs?|l(?![a-z])|crores?|cr(?![a-z])|k(?![a-z])|m(?![a-z])|million)?\s*"
    r"(?P<cur2>inr|usd|gbp|eur|cad|aud|sgd)?\s*"
    r"(?P<per>per\s+(?:annum|year|month|week|day|hour)|/\s*(?:yr|year|mo|month|wk|week|day|hr|hour)|"
    r"p\.?a\.?|a\s+year|a\s+month|an\s+hour|monthly|annually|hourly)?",
    re.IGNORECASE,
)
_SCALE = {
    "lpa": LAKH,
    "lakh": LAKH,
    "lakhs": LAKH,
    "lac": LAKH,
    "lacs": LAKH,
    "l": LAKH,
    "crore": CRORE,
    "crores": CRORE,
    "cr": CRORE,
    "k": 1e3,
    "m": 1e6,
    "million": 1e6,
}


def _interval(text: str) -> SalaryInterval:
    text = text.lower()
    if any(w in text for w in ("month", "/mo")):
        return SalaryInterval.MONTH
    if any(w in text for w in ("hour", "/hr")):
        return SalaryInterval.HOUR
    if "week" in text or "/wk" in text:
        return SalaryInterval.WEEK
    if "day" in text:
        return SalaryInterval.DAY
    return SalaryInterval.YEAR


def parse_money(text: str, *, default_currency: str | None = None) -> Money | None:
    """Parse "12 LPA", "\u20b915,00,000", "$120k", "1.2 crore", "\u20ac5,000 per month"."""
    for match in _MONEY.finditer(text):
        if not match.group("num"):
            continue
        value = float(match.group("num").replace(",", ""))
        unit = (match.group("unit") or "").lower()
        value *= _SCALE.get(unit, 1.0)
        cur = (match.group("cur") or match.group("cur2") or "").lower().rstrip(".")
        currency = _SYMBOLS.get(cur) if cur else None
        if currency is None and unit in {
            "lpa",
            "lakh",
            "lakhs",
            "lac",
            "lacs",
            "crore",
            "crores",
            "cr",
        }:
            currency = "INR"
        interval = _interval(match.group("per") or "")
        if unit == "lpa":
            interval = SalaryInterval.YEAR
        return Money(amount=value, currency=currency or default_currency, interval=interval)
    return None


class CurrencyConverter:
    """Converts with an explicit rate table: ``rates[code]`` is the value of one unit of
    ``code`` in a common base currency (any base, used consistently)."""

    def __init__(self, rates: Mapping[str, float] | None = None) -> None:
        self.rates = {k.upper(): float(v) for k, v in (rates or {}).items() if v > 0}

    def convert(self, amount: float, source: str, target: str) -> float | None:
        """``amount`` in ``source`` expressed in ``target``, or None without rates."""
        source, target = source.upper(), target.upper()
        if source == target:
            return amount
        if source not in self.rates or target not in self.rates:
            return None
        return amount * self.rates[source] / self.rates[target]

    def salary_in(
        self, salary: Salary, currency: str, interval: SalaryInterval = SalaryInterval.YEAR
    ) -> tuple[float | None, float | None] | None:
        """``salary`` as ``(min, max)`` in ``currency`` per ``interval``; None without rates."""
        low, high = salary.annualized()
        out: list[float | None] = []
        for value in (low, high):
            if value is None:
                out.append(None)
                continue
            converted = self.convert(value, salary.currency, currency)
            if converted is None:
                return None
            out.append(annual_to_interval(converted, interval))
        return out[0], out[1]
