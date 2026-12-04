"""Reading and writing calendar dates for date fields and date pickers.

A run types a date it looked up (the member's date of birth, a start date) into a date
field. Sites want it in their own shape: a native ``<input type=date>`` takes
``YYYY-MM-DD``, a text field its placeholder's order ("dd/mm/yyyy", "MM-DD-YYYY",
"DD-MMM-YYYY"), and a picker only its own calendar. This module reads every date a text
can mean (:func:`date_readings`) and writes one in a field's format (:class:`DateFormat`);
the gated session uses it to drive the field (see ``GatedSession._fill_date``).

A text with two readings ("03/04/1990": 3 April or 4 March) is never resolved by guessing:
only by the field's own format, or by the one reading that is a date the run was given.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

__all__ = ["MONTH_NAMES", "DateFormat", "date_readings", "field_format"]

MONTH_NAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_MONTHS = {name: i for i, name in enumerate(MONTH_NAMES, 1)} | {
    name[:3]: i for i, name in enumerate(MONTH_NAMES, 1)
}
_MONTHS["sept"] = 9

_ISO = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T ].*)?")
_NUMERIC = re.compile(r"(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{4})")
_TOKENS = re.compile(r"[a-z]+|\d+")
_ORDINAL = re.compile(r"(\d{1,2})(?:st|nd|rd|th)")
_PART = re.compile(r"d{1,2}|m{1,4}|y{4}|y{2}")
_FORMAT = re.compile(r"(?<![a-z])([dmy]+)\s*([-/. ])\s*([dmy]+)\s*\2\s*([dmy]+)(?![a-z])")


def _make(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def date_readings(text: str) -> set[date]:
    """Every calendar date ``text`` can mean: one for ``1990-02-14``, "14 Feb 1990" or
    "February 14th, 1990"; two for "03/04/1990" (day first or month first); none for
    anything that is not a whole date."""
    raw = " ".join(text.split()).casefold()
    if not raw or len(raw) > 40:
        return set()
    if (iso := _ISO.fullmatch(raw)) is not None:
        found = _make(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        return {found} if found else set()
    if (numeric := _NUMERIC.fullmatch(raw)) is not None:
        first, second, year = (int(g) for g in numeric.groups())
        readings = {_make(year, second, first), _make(year, first, second)}
        return {d for d in readings if d is not None}
    tokens = _TOKENS.findall(_ORDINAL.sub(r"\1", raw))
    months = [_MONTHS[t] for t in tokens if t in _MONTHS]
    numbers = [t for t in tokens if t.isdigit()]
    words = [t for t in tokens if not t.isdigit() and t not in _MONTHS]
    years = [int(t) for t in numbers if len(t) == 4]
    days = [int(t) for t in numbers if len(t) <= 2]
    if len(months) != 1 or len(years) != 1 or len(days) != 1 or len(numbers) != 2:
        return set()
    if any(w not in {"of", "the"} for w in words):
        return set()
    found = _make(years[0], months[0], days[0])
    return {found} if found else set()


@dataclass(frozen=True, slots=True)
class DateFormat:
    """A field's date format read from its placeholder ("dd/mm/yyyy" -> ``("d", "m",
    "y")`` with "/"; ``month_text`` for "MMM", ``two_digit`` padding as written)."""

    order: tuple[str, str, str]
    separator: str
    month_text: int = 0
    """0 for a number, 3 for "Jan", 4 or more for "January"."""
    short_year: bool = False

    def format(self, value: date) -> str:
        """``value`` written in this format."""
        parts: list[str] = []
        for part in self.order:
            if part == "d":
                parts.append(f"{value.day:02d}")
            elif part == "y":
                parts.append(f"{value.year % 100:02d}" if self.short_year else str(value.year))
            elif self.month_text >= 4:
                parts.append(MONTH_NAMES[value.month - 1].capitalize())
            elif self.month_text:
                parts.append(MONTH_NAMES[value.month - 1][:3].capitalize())
            else:
                parts.append(f"{value.month:02d}")
        return self.separator.join(parts)

    def read(self, text: str) -> date | None:
        """The date ``text`` means in this format's order, else its only reading."""
        readings = date_readings(text)
        if len(readings) <= 1:
            return next(iter(readings), None)
        numeric = _NUMERIC.fullmatch(" ".join(text.split()))
        if numeric is None or self.order[2] != "y":
            return None
        first, second, year = (int(g) for g in numeric.groups())
        day, month = (first, second) if self.order[0] == "d" else (second, first)
        return _make(year, month, day)


def field_format(hint: str) -> DateFormat | None:
    """The date format a placeholder or label spells ("dd/mm/yyyy", "MM-DD-YYYY",
    "YYYY-MM-DD", "Date of joining (DD-MMM-YYYY)"), or None when it spells none."""
    match = _FORMAT.search(hint.casefold())
    if match is None:
        return None
    groups = (match.group(1), match.group(3), match.group(4))
    if any(_PART.fullmatch(g) is None for g in groups):
        return None
    order = tuple(g[0] for g in groups)
    if sorted(order) != ["d", "m", "y"]:
        return None
    month = next(g for g in groups if g[0] == "m")
    year = next(g for g in groups if g[0] == "y")
    return DateFormat(
        order=(order[0], order[1], order[2]),
        separator=match.group(2),
        month_text=len(month) if len(month) >= 3 else 0,
        short_year=len(year) == 2,
    )
