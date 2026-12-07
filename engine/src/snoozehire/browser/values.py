"""Answer provenance for model-driven applications (QA1, S2, BF11, ON8).

A tier-2 apply run may only type, select or tick values the engine itself handed out:
the member's contact details and the answers ``lookup_answer`` returned during the run.
:class:`KnownValues` holds those values for one run; a gated session that enforces it
(:class:`TracesAnswers`) refuses ``act`` when a typed value, a chosen option or a ticked
box cannot be traced to one of them, so an invented answer ("years of Kubernetes: 5",
a made-up "Why us" text) never reaches the form. The run then parks as
``needs_answer`` and the member is asked once (ON8).

Matching is by value, after normalisation (case, spacing, punctuation):

* text: equal; or the same phone number (digits, at least 7, allowing a missing country
  prefix); or a truncation (a prefix of at least 20 characters, for length-limited
  fields);
* options (select, radio, option, checkbox lists): equal, Yes/No equivalents
  ("Yes, I am authorised" for ``True``), or the option starting with or containing the
  known value as whole words ("India (+91)" for "India", "4 years" for 4);
* a single checkbox: its label is an option of a known value, or the question of an
  answer that was ``True``/"Yes", or a plain consent box ("I agree to the terms");
* a date: the same calendar date as a known one in another shape ("14/02/1990" for a
  saved "1990-02-14"), so the run may write it the way the field asks.

A one-word part of a longer known value never counts ("5" is not traced by "15 years"),
and the parts of the member's name and the country code count only as a whole typed
value: inside an option or a box label, "in" or "Will" would trace anything.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from datetime import date
from typing import Protocol, runtime_checkable

from snoozehire.contracts.resume import AnswerValue, ContactInfo

from .dates import date_readings

__all__ = ["KnownValues", "TracesAnswers", "is_consent_label"]

_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)
_YES = frozenset({"yes", "y", "true"})
_NO = frozenset({"no", "n", "false"})
_MIN_TRUNCATION = 20
_MIN_PHONE_DIGITS = 7
_MIN_QUESTION_WORDS = 3
_CONSENT = re.compile(
    r"\b(i agree|i consent|i accept|i acknowledge|i(?: have|['\u2019]ve) read|i certify|"
    r"i confirm that|"
    r"i understand|agree to (the|your)|consent to (the|my)|accept (the|your)|"
    r"privacy (policy|notice|statement)|terms ?(of|and|&) ?(use|service|conditions)|"
    r"data (protection|processing))\b",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return _NON_WORD.sub(" ", folded).strip()


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(_norm(text).split())


def _digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdigit())


def _value_texts(value: AnswerValue) -> list[str]:
    """Every form text an answer value may take (bool -> Yes/No, list -> items + joined)."""
    if isinstance(value, bool):
        return ["Yes" if value else "No"]
    if isinstance(value, int | float):
        number = float(value)
        return [str(int(number)) if number.is_integer() else f"{number:g}"]
    if isinstance(value, list):
        return [*value, ", ".join(value)]
    return [value]


def _truthy(value: AnswerValue) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _norm(value) in _YES
    return False


def _starts_with(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    return bool(needle) and haystack[: len(needle)] == needle


def _contains(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    size = len(needle)
    if not size or size > len(haystack):
        return False
    return any(haystack[i : i + size] == needle for i in range(len(haystack) - size + 1))


def is_consent_label(label: str) -> bool:
    """True for a plain consent or acknowledgement box ("I agree to the privacy policy")."""
    return bool(_CONSENT.search(label))


class KnownValues:
    """The values one model run may enter into a form (see the module docstring)."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        self._texts: dict[str, str] = {}
        self._exact: set[str] = set()
        """Values that only ever match a whole typed text (name parts, the country
        code): as words inside an option or a box label they would trace anything
        ("Will", "Mark", "in")."""
        self._true_questions: set[str] = set()
        for value in values:
            self.add(value)

    def __len__(self) -> int:
        return len(self._texts) + len(self._exact)

    def add(self, value: str) -> None:
        """Allow one value (contact details, a standing answer's text)."""
        norm = _norm(value)
        if norm:
            self._texts.setdefault(norm, value)

    def add_exact(self, value: str) -> None:
        """Allow ``value`` only as a whole typed text, never inside an option or label."""
        norm = _norm(value)
        if norm:
            self._exact.add(norm)

    def add_contact(self, contact: ContactInfo) -> None:
        """Allow the member's contact details (ON3). The parts of the name and the country
        code are allowed only as whole typed values (a first-name or country field)."""
        self.add(contact.full_name)
        for part in contact.full_name.split():
            self.add_exact(part)
        self.add(str(contact.email))
        for value in (contact.phone, contact.city):
            if value:
                self.add(value)
        if contact.country:
            self.add_exact(contact.country)
        for link in contact.links.values():
            self.add(link)

    def add_answer(self, question: str, value: AnswerValue) -> None:
        """Allow every form text of an answer ``lookup_answer`` returned (BF10)."""
        for text in _value_texts(value):
            self.add(text)
        if _truthy(value) and _norm(question):
            self._true_questions.add(_norm(question))

    def traces_text(self, value: str) -> bool:
        """True when typed ``value`` is one of the known values (see module docstring)."""
        norm = _norm(value)
        if not norm:
            return True  # clearing a field enters nothing
        if norm in self._texts or norm in self._exact:
            return True
        if date_readings(value) & self.dates():
            return True
        digits = _digits(value)
        for known_norm, raw in self._texts.items():
            if len(norm) >= _MIN_TRUNCATION and known_norm.startswith(norm):
                return True
            known_digits = _digits(raw)
            if (
                len(digits) >= _MIN_PHONE_DIGITS
                and len(known_digits) >= _MIN_PHONE_DIGITS
                and (known_digits.endswith(digits) or digits.endswith(known_digits))
                and not any(ch.isalpha() for ch in value)
            ):
                return True
        return False

    def dates(self) -> set[date]:
        """The calendar dates the known values name (each with one reading only)."""
        found: set[date] = set()
        for raw in self._texts.values():
            readings = date_readings(raw)
            if len(readings) == 1:
                found |= readings
        return found

    def traces_option(self, label: str) -> bool:
        """True when choosing the option ``label`` is backed by a known value."""
        option = _tokens(label)
        if not option:
            return False
        for known_norm in self._texts:
            known = tuple(known_norm.split())
            if option == known:
                return True
            if known_norm in _YES | _NO and option[0] in (_YES if known_norm in _YES else _NO):
                return True
            if _starts_with(option, known) or _contains(option, known):
                return True
        return False

    def traces_checkbox(self, label: str) -> bool:
        """True when ticking the box ``label`` is backed by a known value or is a plain
        consent box."""
        if is_consent_label(label) or self.traces_option(label):
            return True
        box = _tokens(label)
        if not box:
            return False
        for question in self._true_questions:
            asked = tuple(question.split())
            shorter = min(len(box), len(asked))
            if box == asked or (
                shorter >= _MIN_QUESTION_WORDS and (_contains(asked, box) or _contains(box, asked))
            ):
                return True
        return False


@runtime_checkable
class TracesAnswers(Protocol):
    """A gated session that can refuse values the run cannot trace (QA1)."""

    def require_traced_answers(self, known: KnownValues) -> None:
        """From now on, refuse ``act`` values that ``known`` does not trace."""
        ...
