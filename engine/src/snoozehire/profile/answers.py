"""Answering screening questions from the member's own data (ON3, ON4, ON8, BF10-BF13).

:class:`ProfileAnswerProvider` implements
:class:`~snoozehire.contracts.resume.AnswerProvider` for one member. It tries, in order:

1. a standing answer saved on the profile under the question's key (ON3);
2. work authorisation, sponsorship first (BF13);
3. voluntary EEO questions -> the member's choice, default "prefer not to say" (ON3);
4. country-pack fields: notice period, current and expected pay (converted between
   lakhs, intervals and currencies, BF12), relocation, years of experience (from the
   fact bank, never estimated), current city;
5. the Q&A bank (BF10);
6. housekeeping answers that follow from the contact details: country, phone country
   code, a mobile number's type (:mod:`.derived`).

Every answer is then fitted to the field: a select or radio answer must match one of
the offered options, a number must be numeric, a text must fit ``max_length``. If
anything is uncertain the provider returns **None** and the caller parks the job as
``needs_answer``; it never guesses (BF11). :meth:`learn` saves a new answer so the
question is asked only once (ON8).

A Q&A-bank entry learnt by ``lookup_answer`` (ADR-0012) may be a wording **alias** of
another answer slot (``alias_of``: ``qa:<key>``, ``standing:<key>`` or ``field:<name>``,
see :data:`FIELD_SLOTS`); it is resolved at lookup time, so it follows the member's
current answer, and answers with source ``MAPPED``. :meth:`ProfileAnswerProvider.slot_catalogue`
and :meth:`ProfileAnswerProvider.answer_from_slot` serve the model step that maps a new
wording to a slot (:mod:`.slots`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime

from rapidfuzz import fuzz

from snoozehire.contracts.errors import MemberScopeViolation
from snoozehire.contracts.jobs import Salary, SalaryInterval
from snoozehire.contracts.resume import (
    Answer,
    AnswerSource,
    AnswerValue,
    FactBank,
    FactKind,
    FieldType,
    Profile,
    QaEntry,
    QaOrigin,
    ScreeningQuestion,
)
from snoozehire.scoring.terms import Vocabulary, canonical_skill, find_terms
from snoozehire.screening.locations import LocationResolver, fold

from .converters import CurrencyConverter, days_to_months, days_to_weeks, format_lakhs
from .country_packs import EEO_DEFAULT, FieldKey, SalaryStyle, currency_for, match_field, pack_for
from .derived import (
    TRUTH_DECLARATION,
    asks_which_citizenship,
    citizenship_answer,
    contact_answer,
    is_truth_declaration,
    plain_question,
)
from .education import currency_answer, education_answer, experience_level_answer
from .qa_bank import QaBank, question_key
from .work_auth import answer_authorization, classify, country_in

__all__ = [
    "COMMUTE_TO_TARGET_CITIES",
    "DEFAULT_SKILL_YEARS",
    "EEO_IF_REQUIRED_SUFFIX",
    "FIELD_SLOTS",
    "ProfileAnswerProvider",
    "closest_option",
    "consent_option",
    "current_role",
    "current_role_answer",
    "fit_answer",
    "is_sensitive",
    "option_map_key",
]

DEFAULT_SKILL_YEARS = "default_skill_years"
"""Standing answer the member may set: their years for a skill the fact bank has no
years for (answers "years of experience with <skill>" instead of asking each time)."""

EEO_IF_REQUIRED_SUFFIX = "_if_required"
"""Suffix of a standing answer (``eeo_gender_if_required``) the member may set: their
answer to that diversity question only when the form offers no way to decline; where it
offers one, "prefer not to say" is still chosen."""

COMMUTE_TO_TARGET_CITIES = "commute_to_target_cities"
"""Standing answer the member may set ("Yes"): answer Yes to commuting or working from
the office when the question names only cities the member searches in."""

FIELD_SLOTS: dict[str, str] = {
    "notice_period": "What is your notice period?",
    "start_now": "Can you start immediately?",
    "total_experience": "How many years of total professional experience do you have?",
    "current_pay": "What is your current CTC?",
    "expected_pay": "What is your expected CTC?",
    "relocation": "Are you willing to relocate?",
    "current_city": "What is your current city?",
    "current_company": "Current company",
    "current_title": "Current job title",
}
"""Answer slots derived from the profile and fact bank (``field:<name>``), by a wording
the rules below answer. A slot is asked with the new question's field type and options,
so the answer is shaped for the form ("Immediately", "3-5 years")."""

_MAX_DEPTH = 2
"""Alias hops followed at most (an alias of an alias); more is refused, never looped."""
_MAX_QA_SLOTS = 150

_WORK_RIGHTS = re.compile(r"\bwork(?:ing)? rights?\b", re.IGNORECASE)

_PRIMARY_SKILLS = re.compile(
    r"\b(?:primary|key|core|main|top|technical)\s+skill(?:s|\s*set)?\b|^\s*skills?(?:\s*set)?\W*$",
    re.IGNORECASE,
)
_TOP_SKILLS = 6

_START_NOW = re.compile(
    r"\b(?:start|join)(?:ing)? (?:immediately|right away|asap|now)\b|"
    r"\bimmediate(?:ly)? (?:joiner|joining|start|available)\b|\bavailable to (?:start|join) immediately\b",
    re.IGNORECASE,
)

_COMMUTE = re.compile(
    r"\bcommut\w*|\bwork(?:ing)? from (?:the |your )?office\b|\b(?:on-?site|in-?office)\b|"
    r"\b(?:come|report(?:ing)?) to (?:the |our )?office\b",
    re.IGNORECASE,
)

_YES = ("yes", "y", "true", "i am", "i do", "i will", "agree", "i agree", "accept")
_NO = ("no", "n", "false", "i am not", "i do not", "i don't", "i will not", "decline")
_DECLINE = (
    "prefer not to say",
    "prefer not to answer",
    "decline to self identify",
    "decline to self-identify",
    "i don't wish to answer",
    "i do not wish to answer",
    "i do not want to answer",
    "choose not to disclose",
    "not specified",
    "decline to answer",
)


_OPTION_FITTED = frozenset(
    {
        AnswerSource.STANDING_ANSWER,
        AnswerSource.QA_BANK,
        AnswerSource.MAPPED,
        AnswerSource.AI_CHOSEN,
    }
)
"""Sources whose saved text answer may be fitted to the option that means it."""


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _affirmative(value: str) -> bool:
    return _norm(value) in {_norm(w) for w in _YES}


_GRANTS = re.compile(r"^(?:i )?(?:consent|agree|accept)\b|^yes\b", re.IGNORECASE)
_REFUSES = re.compile(r"\b(?:not|don ?t|do not|decline|withdraw|refuse|no)\b", re.IGNORECASE)


def consent_option(options: Sequence[str]) -> str | None:
    """The single option that grants consent ("Consent for all jobs", "I agree"), or
    None when there is none or more than one (then the member is asked)."""
    granting = [o for o in options if _GRANTS.search(_norm(o)) and not _REFUSES.search(_norm(o))]
    return granting[0] if len(granting) == 1 else None


_BARE_NUMBER = re.compile(r"\s*(\d+(?:\.\d+)?)\s*")
_NUMBERS = re.compile(r"\d+(?:\.\d+)?")
_COMPARED = re.compile(
    r"\b(?:less|fewer|under|below|more|above|over|greater|upto|up to|within|max\w*|min\w*)\b|[<>]",
    re.IGNORECASE,
)
"""Options that compare ("Less than 5", "More than 5"): a number is fitted to them by
range only, never because the option names the same number."""
_PARTS = re.compile(r"\s*[,;]\s*")


def _option_for(value: AnswerValue, options: Sequence[str]) -> str | None:
    """The single option that means ``value``, or None."""
    if isinstance(value, bool):
        words = _YES if value else _NO
        hits = [
            o
            for o in options
            if _norm(o) in {_norm(w) for w in words} or _norm(o).startswith(words[0] + " ")
        ]
        return hits[0] if len(hits) == 1 else None
    if isinstance(value, list):
        return None
    text = _norm(str(value) if not isinstance(value, float) else f"{value:g}")
    exact = [o for o in options if _norm(o) == text]
    if len(exact) == 1:
        return exact[0]
    if text in {_norm(d) for d in _DECLINE}:
        declines = [o for o in options if any(_norm(d) in _norm(o) for d in _DECLINE)]
        return declines[0] if len(declines) == 1 else None
    number = _BARE_NUMBER.fullmatch(value) if isinstance(value, str) else None
    if isinstance(value, int | float) or number is not None:
        amount = float(number.group(1)) if number is not None else float(value)
        # Seen live: a saved "5" against "1 month" ... "5 months" ... parked a job.
        same = [
            o
            for o in options
            if not _COMPARED.search(o) and [float(n) for n in _NUMBERS.findall(o)] == [amount]
        ]
        if len(same) == 1:
            return same[0]
        if same:
            return None  # "5 months" and "5 years": which unit is unknown
        # Seen live: 1.5 years against "0-1 Years", "1-2 Years", "2-5 Years", "5+ Years".
        ranged = _range_option(amount, options)
        if ranged is not None:
            return ranged
    elif text and not text[0].isdigit():
        # The one option that starts with the answer as whole words ("Full" is "Full
        # work rights"); a number never, so "1" is not "10 years".
        leading = [o for o in options if f"{_norm(o)} ".startswith(f"{text} ")]
        if len(leading) == 1:
            return leading[0]
    scored = sorted(((fuzz.ratio(text, _norm(o)), o) for o in options), reverse=True)
    if scored and scored[0][0] >= 92 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        return scored[0][1]
    return None


_UNIT = r"(?:\s*(?:years?|yrs?)\b)?"
_SPAN = re.compile(rf"(\d+(?:\.\d+)?){_UNIT}\s*(?:-|\u2013|to)\s*(\d+(?:\.\d+)?)")
_AT_LEAST = re.compile(r"(\d+(?:\.\d+)?)\s*\+|(?:more than|above|over|at least)\s*(\d+(?:\.\d+)?)")
_BELOW = re.compile(r"(?:less than|under|below|<)\s*(\d+(?:\.\d+)?)")
_SINGLE = re.compile(r"\s*(\d+)\s*(?:years?|yrs?)?\s*", re.IGNORECASE)


def _bounds(option: str) -> tuple[float, float] | None:
    """The half-open range ``[low, high)`` an option like "1-2 Years", "3 Years - 5
    Years", "5+", "Less than 1 year" or a single whole year ("4 Years": ``[4, 5)``) names,
    or None. Only options with exactly one number shape count."""
    text = option.casefold()
    found: list[tuple[float, float]] = []
    for match in _SPAN.finditer(text):
        found.append((float(match.group(1)), float(match.group(2))))
    for match in _AT_LEAST.finditer(text):
        found.append((float(match.group(1) or match.group(2)), math.inf))
    for match in _BELOW.finditer(text):
        found.append((0.0, float(match.group(1))))
    if not found and (single := _SINGLE.fullmatch(text)) is not None:
        # Seen live: a "total years of experience" dropdown of "1 Year" ... "5+ Years"
        # parked a job although the fact bank gives the years.
        low = float(single.group(1))
        found.append((low, low + 1))
    return found[0] if len(found) == 1 else None


def _range_option(value: float, options: Sequence[str]) -> str | None:
    """The single option whose range holds ``value``: ``low <= value < high`` first
    (so 2 years is "2-5", not "1-2"), then the closed range; None when none or several."""
    spans = [(o, b) for o in options if (b := _bounds(o)) is not None]
    for closed in (False, True):
        hits = [
            o for o, (lo, hi) in spans if lo <= value and (value <= hi if closed else value < hi)
        ]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None
    return None


def fit_answer(value: AnswerValue, question: ScreeningQuestion) -> AnswerValue | None:
    """``value`` shaped for ``question``'s field, or None when it does not fit (BF11)."""
    kind = question.field_type
    if kind in {FieldType.SELECT, FieldType.RADIO}:
        if not question.options:
            return value if isinstance(value, str) else None
        return _option_for(value, question.options)
    if kind is FieldType.MULTISELECT:
        if not question.options:
            return value if isinstance(value, list) else [str(value)]
        if isinstance(value, list):
            mapped = [_option_for(i, question.options) for i in value]
            return None if any(m is None for m in mapped) else [m for m in mapped if m is not None]
        whole = _option_for(value, question.options)
        if whole is not None:
            return [whole]
        if not isinstance(value, str):
            return None
        # "Select all that apply" against a saved "Telecom, Fintech": every listed option
        # a part of the saved answer names (seen live: parked as if nothing was saved).
        picks = [
            o
            for part in _PARTS.split(value)
            if part and (o := _option_for(part, question.options)) is not None
        ]
        return list(dict.fromkeys(picks)) or None
    if kind is FieldType.CHECKBOX:
        if isinstance(value, bool):
            return value
        text = _norm(str(value))
        if text in {_norm(w) for w in _YES}:
            return True
        if text in {_norm(w) for w in _NO}:
            return False
        return None
    if kind is FieldType.NUMBER:
        if isinstance(value, bool | list):
            return None
        if isinstance(value, float | int):
            return float(value)
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", value)
        return float(match.group(1)) if match else None
    if kind is FieldType.FILE:
        return None
    if isinstance(value, bool):
        text = "Yes" if value else "No"
    elif isinstance(value, list):
        text = ", ".join(value)
    elif isinstance(value, float | int):
        text = f"{value:g}"
    else:
        text = value
    if question.max_length is not None and len(text) > question.max_length:
        return None
    return text


_SENSITIVE = re.compile(
    r"\b(?:gender|sex|sexual|race|racial|ethnic\w*|disab\w*|veteran|military|religio\w*|"
    r"caste|pronoun\w*|marital|pregnan\w*|age|date of birth|dob|criminal|convict\w*|felony|"
    r"citizen\w*|nationalit\w*|visas?|sponsor\w*|authori[sz]\w*|right to work|work permit|"
    r"salary|ctc|pay|compensation)\b",
    re.IGNORECASE,
)
"""Questions whose option is never fitted by closeness, only taken as saved (EEO and
personal data, work rights, pay): a near option there is a different answer."""

_STOP = frozenset({"a", "an", "and", "or", "the", "of", "in", "for", "to", "on", "at", "via"})
_NEGATING = frozenset({"not", "no", "non", "never", "without", "other", "others"})
_OPTION_MAP = " => "
"""Joins a question key and a saved answer in the key of an option mapping (see
:func:`option_map_key`); never part of a question key, which keeps letters, digits,
``+``, ``#`` and single spaces only."""


def is_sensitive(question: ScreeningQuestion) -> bool:
    """True for a question whose saved answer must match an option as saved (never by
    closeness, never by the model's choice): EEO and personal data, work rights, pay."""
    text = question.text
    return (
        bool(_SENSITIVE.search(text))
        or classify(text) is not None
        or (match_field(text, country_in(text)) is FieldKey.EEO)
    )


def option_map_key(question: str, value: AnswerValue) -> str:
    """The Q&A-bank key under which the option chosen for ``value`` (the member's saved
    answer to ``question``) is kept, so the next form with that question reuses it."""
    return f"{question_key(question)}{_OPTION_MAP}{question_key(str(value))}"


def _content(text: str) -> frozenset[str]:
    return frozenset(t for t in _norm(text).split() if t not in _STOP)


def closest_option(value: AnswerValue, options: Sequence[str]) -> str | None:
    """The one option that holds the saved ``value`` by its words, when none matches it
    as saved: an option with every word of the answer ("Social Media - LinkedIn" for
    "LinkedIn"), else an option all of whose words are in the answer ("Engineering" for
    "Software Engineering"). None when no option or several do, for Yes / No, a number
    or a decline, and when the option negates or adds "other": one shared word ("Software
    Engineering" and "Engineering Management") is never enough."""
    if not isinstance(value, str):
        return None
    text = _norm(value)
    if (
        not text
        or text in {_norm(w) for w in (*_YES, *_NO)}
        or any(ch.isdigit() for ch in text)
        or text in {_norm(d) for d in _DECLINE}
    ):
        return None
    wanted = _content(value)
    if not wanted:
        return None
    named = [(o, _content(o)) for o in options]
    named = [(o, words) for o, words in named if words and not (words & _NEGATING) - wanted]
    holds = [o for o, words in named if wanted <= words]
    within = [o for o, words in named if words <= wanted]
    for hits in (holds, within):
        if len(hits) == 1:
            return hits[0]
        if hits:
            return None
    return None


class ProfileAnswerProvider:
    """One member's :class:`~snoozehire.contracts.resume.AnswerProvider` (ON8, BF11).

    ``converter`` holds the currency rates the member configured (none by default:
    a different-currency pay question is then parked). ``reference_date`` is "today"
    for experience totals of current roles.
    """

    def __init__(
        self,
        profile: Profile,
        qa_bank: QaBank,
        *,
        fact_bank: FactBank | None = None,
        converter: CurrencyConverter | None = None,
        reference_date: date | None = None,
        target_cities: Sequence[str] = (),
    ) -> None:
        if qa_bank.member_id != profile.member_id or (
            fact_bank is not None and fact_bank.member_id != profile.member_id
        ):
            msg = "profile, Q&A bank and fact bank must belong to the same member"
            raise MemberScopeViolation(msg)
        self.profile = profile
        self.qa_bank = qa_bank
        self.fact_bank = fact_bank
        self.converter = converter or CurrencyConverter()
        self.reference_date = reference_date
        self.target_cities = tuple(target_cities)
        """The member's searched cities (``locations.cities``), for commute questions."""

    # ------------------------------------------------------------------ protocol

    async def answer(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        """Return the answer, or None to park as ``needs_answer`` (BF11)."""
        question = plain_question(question)
        key = question.key or question_key(question.text)
        country = (country or self.profile.contact.country or "").upper() or None
        candidate = self._candidate(question, key, country)
        if candidate is None:
            return None
        source, value = candidate
        # When the best source does not fit the field, ask: never fall through to a
        # weaker source or pick an option at random (BF11).
        fitted = fit_answer(value, question)
        if fitted is not None:
            return Answer(value=fitted, source=source, question_key=key)
        if not self._fits_by_option(question, source, value):
            return None
        mapped = self.saved_option(question, value, country)
        if mapped is not None:
            return mapped
        near = closest_option(value, question.options)
        return None if near is None else Answer(value=near, source=source, question_key=key)

    @staticmethod
    def _fits_by_option(question: ScreeningQuestion, source: AnswerSource, value: object) -> bool:
        """A saved text answer to a dropdown or radio question that is not sensitive: it
        may be fitted to the option that means it (seen live: "LinkedIn" saved for "How
        did you hear about us?" against "Job Board" and "Social Network")."""
        return (
            source in _OPTION_FITTED
            and isinstance(value, str)
            and question.field_type in {FieldType.SELECT, FieldType.RADIO}
            and bool(question.options)
            and not is_sensitive(question)
        )

    def unfitted(self, question: ScreeningQuestion, *, country: str | None = None) -> str | None:
        """The member's saved text answer to ``question`` when no offered option matches
        it (as saved, by a kept mapping or by its words) and the question may be fitted
        (see :meth:`_fits_by_option`); else None. The model may then choose the option
        that means it (:mod:`.slots`)."""
        question = plain_question(question)
        key = question.key or question_key(question.text)
        country = (country or self.profile.contact.country or "").upper() or None
        candidate = self._candidate(question, key, country)
        if candidate is None:
            return None
        source, value = candidate
        if fit_answer(value, question) is not None or not self._fits_by_option(
            question, source, value
        ):
            return None
        if self.saved_option(question, value, country) is not None:
            return None
        if closest_option(value, question.options) is not None:
            return None
        return value if isinstance(value, str) else None

    def unmatched(self, question: ScreeningQuestion, *, country: str | None = None) -> str | None:
        """The member's saved answer to this very question (standing answer or Q&A bank)
        when it fits none of the question's options, as text, so a park can say so
        rather than "no saved answer". None otherwise, and always for a sensitive
        question (its answer is not repeated in a park)."""
        question = plain_question(question)
        if not question.options or is_sensitive(question):
            return None
        key = question.key or question_key(question.text)
        country = (country or self.profile.contact.country or "").upper() or None
        saved: AnswerValue | None = self.profile.standing_answers.get(key)
        if saved is None:
            entry = self.qa_bank.get(question_key(question.text), country)
            saved = None if entry is None or entry.alias_of is not None else entry.answer
        if saved is None or fit_answer(saved, question) is not None:
            return None
        return ", ".join(saved) if isinstance(saved, list) else str(saved)

    def saved_option(
        self, question: ScreeningQuestion, value: AnswerValue, country: str | None
    ) -> Answer | None:
        """The option kept for ``value`` on this question (:func:`option_map_key`), when
        the form offers it."""
        entry = self.qa_bank.get(option_map_key(question.text, value), country)
        if entry is None:
            return None
        fitted = fit_answer(entry.answer, question)
        if fitted is None:
            return None
        self.qa_bank.record_use(entry)
        source = (
            AnswerSource.AI_CHOSEN
            if entry.origin is QaOrigin.AI_CHOSEN and entry.review
            else AnswerSource.QA_BANK
        )
        return Answer(
            value=fitted, source=source, question_key=question.key or question_key(question.text)
        )

    def learn(
        self,
        question: ScreeningQuestion,
        value: AnswerValue,
        *,
        country: str | None = None,
        overwrite: bool = False,
    ) -> QaEntry:
        """Save a member-given answer so the question is asked only once (ON8, BF10)."""
        key = question.key or question_key(question.text)
        return self.qa_bank.add(question.text, value, country=country, overwrite=overwrite, key=key)

    # ------------------------------------------------------------------ answer slots

    def slot_catalogue(self, country: str | None = None) -> dict[str, str]:
        """The answer slots a new wording may be mapped to (ADR-0012), slot -> question:
        the member's saved Q&A wordings (not aliases), standing-answer keys, and the
        :data:`FIELD_SLOTS` this profile can answer. Only questions, never answers."""
        country = (country or self.profile.contact.country or "").upper() or None
        slots: dict[str, str] = {}
        saved = [
            e
            for e in self.qa_bank.entries()
            if e.alias_of is None and e.country in {None, country} and _OPTION_MAP not in e.key
        ]
        for entry in sorted(saved, key=lambda e: -e.times_used)[:_MAX_QA_SLOTS]:
            slots[f"qa:{entry.key}"] = entry.question
        for name in self.profile.standing_answers:
            slots[f"standing:{name}"] = name.replace("_", " ")
        for name, text in FIELD_SLOTS.items():
            probe = ScreeningQuestion(text=text)
            if self._candidate(probe, question_key(text), country, _MAX_DEPTH) is not None:
                slots[f"field:{name}"] = text
        return slots

    def answer_from_slot(
        self, slot: str, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        """The member's answer in ``slot``, fitted to ``question``'s field (source
        ``MAPPED``), or None when the slot is empty or its answer does not fit (BF11)."""
        question = plain_question(question)
        key = question.key or question_key(question.text)
        country = (country or self.profile.contact.country or "").upper() or None
        value = self.slot_value(slot, question, country)
        fitted = None if value is None else fit_answer(value, question)
        if fitted is None:
            return None
        return Answer(value=fitted, source=AnswerSource.MAPPED, question_key=key)

    def slot_value(
        self, slot: str, question: ScreeningQuestion, country: str | None, depth: int = 0
    ) -> AnswerValue | None:
        """The raw answer held by ``slot`` for ``question`` (see :meth:`slot_catalogue`)."""
        if depth > _MAX_DEPTH:
            return None
        kind, _, name = slot.partition(":")
        if kind == "standing":
            return self.profile.standing_answers.get(name)
        if kind == "qa":
            target = self.qa_bank.get(name, country)
            if target is None:
                return None
            if target.alias_of is not None:
                return self.slot_value(target.alias_of, question, country, depth + 1)
            return self.qa_bank.record_use(target).answer
        if kind == "field" and name in FIELD_SLOTS:
            text = FIELD_SLOTS[name]
            asked = question.model_copy(update={"text": text, "key": ""})
            found = self._candidate(asked, question_key(text), country, depth + 1)
            return None if found is None else found[1]
        return None

    def _bank_answer(
        self, entry: QaEntry, question: ScreeningQuestion, country: str | None, depth: int
    ) -> tuple[AnswerSource, AnswerValue] | None:
        """A Q&A-bank entry's answer: an alias resolved through its slot (``MAPPED``), an
        AI-chosen one not yet confirmed as ``AI_CHOSEN``, else ``QA_BANK``."""
        if entry.alias_of is not None:
            value = self.slot_value(entry.alias_of, question, country, depth + 1)
            if value is None:
                return None
            self.qa_bank.record_use(entry)
            return AnswerSource.MAPPED, value
        source = (
            AnswerSource.AI_CHOSEN
            if entry.origin is QaOrigin.AI_CHOSEN and entry.review
            else AnswerSource.QA_BANK
        )
        return source, self.qa_bank.record_use(entry).answer

    # ------------------------------------------------------------------ sources

    def _candidate(
        self, question: ScreeningQuestion, key: str, country: str | None, depth: int = 0
    ) -> tuple[AnswerSource, AnswerValue] | None:
        text = question.text
        standing = self.profile.standing_answers.get(key)
        if standing is not None:
            return AnswerSource.STANDING_ANSWER, standing
        # The member's own answer to this very question beats one derived from the
        # profile. Seen live: a Yes / No "CTC range ..." question was matched to the
        # current-pay field, whose figure fits neither option, so the member's saved
        # "No" was never reached and the job stayed parked.
        own = self.qa_bank.get(question_key(text), country)
        own_answer = None if own is None else self._bank_answer(own, question, country, depth)
        # Only when it fits this question's options: "Full" saved for "Work rights" must
        # not stop the rule that picks "Full work rights" (seen live, a regression).
        if own_answer is not None and fit_answer(own_answer[1], question) is not None:
            return own_answer
        contact = self._contact_value(key) or self._contact_value(contact_key(text) or "")
        # A Yes / No question about a contact detail ("current location should be
        # <city>", keyed "city" by the adapter) asks about the value, not for it: the
        # field rules below answer it. Seen live: the city fit neither option, so parked.
        if contact is not None and not _yes_no(question.options):
            return AnswerSource.PROFILE, contact
        if is_truth_declaration(question):
            # Ticked only when the member opted in once; otherwise asked, as before.
            consent = self.profile.standing_answers.get(TRUTH_DECLARATION)
            return None if consent is None else (AnswerSource.STANDING_ANSWER, consent)
        rights = self._work_rights(question, country)
        if rights is not None:
            return AnswerSource.PROFILE, rights
        if asks_which_citizenship(question):
            # "Country of citizenship" asks for a country, never a yes/no.
            citizen_of = [w.country for w in self.profile.work_authorization if w.citizen]
            country_name = citizenship_answer(question, citizen_of)
            return None if country_name is None else (AnswerSource.PROFILE, country_name)
        if classify(text) is not None:
            auth = answer_authorization(self.profile, text, country)
            return None if auth is None else (AnswerSource.PROFILE, auth)
        # Before the pay rules: "Currency for Expected CTC" asks for a currency, not pay.
        currency = currency_answer(question, self._pay_currency(country))
        if currency is not None:
            return AnswerSource.PROFILE, currency
        field = match_field(text, country_in(text) or country)
        if field is FieldKey.EEO:
            chosen = self._eeo_standing(text)
            if chosen is not None:
                return AnswerSource.STANDING_ANSWER, chosen
            # The member's answer only for a choice that offers no way to decline (seen
            # live: a required Gender dropdown without "prefer not to say" parked a job).
            fallback = self._eeo_standing(text, suffix=EEO_IF_REQUIRED_SUFFIX)
            if (
                fallback is not None
                and question.options
                and _option_for(EEO_DEFAULT, question.options) is None
            ):
                return AnswerSource.STANDING_ANSWER, fallback
            return AnswerSource.DEFAULT, EEO_DEFAULT
        if field is FieldKey.GDPR_CONSENT:
            consent = self.profile.standing_answers.get("gdpr_consent")
            if consent is None:
                return None
            # The member's "Yes" picks the one option that grants consent ("Consent for
            # all jobs", "I agree"), when there is exactly one.
            granted = consent_option(question.options) if _affirmative(consent) else None
            return AnswerSource.STANDING_ANSWER, granted or consent
        if field is not None:
            value = self._field_value(field, question, country)
            if value is not None:
                return value
        entry = self.qa_bank.find(text, country=country)
        found = None if entry is None else self._bank_answer(entry, question, country, depth)
        if found is not None:
            return found
        # Last: housekeeping answers that follow from the contact details (country,
        # phone country code, a mobile number's type) and the education and roles in the
        # fact bank; never over the member's own.
        derived = contact_answer(question, self.profile.contact)
        if derived is not None:
            return AnswerSource.PROFILE, derived
        studied = education_answer(question, self.fact_bank, self._today())
        if studied is not None:
            return AnswerSource.FACT_BANK, studied
        role = current_role_answer(question, key, self.fact_bank)
        if role is not None:
            return AnswerSource.FACT_BANK, role
        before = worked_there_answer(question, self.fact_bank)
        if before is not None:
            return AnswerSource.FACT_BANK, before
        adult = minimum_age_answer(question, self.fact_bank)
        if adult is not None:
            return AnswerSource.FACT_BANK, adult
        place = preferred_location_answer(question, self.profile.preferred_cities)
        if place is not None:
            return AnswerSource.PROFILE, place
        if self._commutes_to_a_target_city(question.text):
            return AnswerSource.STANDING_ANSWER, True
        now = self._starts_now(question.text)
        if now is not None:
            return AnswerSource.PROFILE, now
        level = experience_level_answer(question, self.fact_bank)
        if level is not None:
            return AnswerSource.FACT_BANK, level
        skills = self._primary_skills(question)
        if skills is not None:
            return AnswerSource.FACT_BANK, skills
        if field is FieldKey.SKILL_EXPERIENCE:
            # Last resort, after the fact bank and the member's own saved answers: the
            # member's declared answer for a skill the fact bank has no years for.
            default = self._default_skill_years()
            if default is not None:
                return AnswerSource.STANDING_ANSWER, default
        return None

    def _pay_currency(self, country: str | None) -> str | None:
        """The currency pay questions are answered in for ``country`` (see :meth:`_pay`)."""
        salary = self.profile.current_pay or self.profile.expected_pay
        return currency_for(country) or (salary.currency if salary is not None else None)

    def _contact_value(self, key: str) -> str | None:
        """Identity fields from the profile's contact details (ON3), by the canonical
        question keys the tier-1 adapters emit (``QuestionKey``)."""
        contact = self.profile.contact
        names = contact.full_name.split()
        links = {name.casefold(): url for name, url in contact.links.items()}
        values: dict[str, str | None] = {
            "full_name": contact.full_name,
            "first_name": names[0] if names else None,
            "preferred_name": names[0] if names else None,
            "last_name": " ".join(names[1:]) or None,
            "email": str(contact.email),
            "phone": contact.phone,
            "city": contact.city,
            "linkedin_url": links.get("linkedin"),
            "github_url": links.get("github"),
            # Seen live: "online portfolio URL" parked though the profile has GitHub and
            # LinkedIn links; the member's own public work, never a made-up URL.
            "portfolio_url": links.get("portfolio")
            or links.get("website")
            or links.get("github")
            or links.get("linkedin"),
        }
        value = values.get(key)
        return value.strip() or None if value else None

    def _starts_now(self, text: str) -> bool | None:
        """ "Can you start / join immediately?": yes exactly when the profile's notice
        period is 0 days, no when it is longer; None (asked) when the profile has none.
        Seen live: two LinkedIn applications parked on it although the profile says it."""
        days = self.profile.notice_period_days
        if days is None or not _START_NOW.search(text):
            return None
        return days == 0

    def _work_rights(self, question: ScreeningQuestion, country: str | None) -> str | None:
        """ "Work rights: Full or Limited" (Australian-style forms): Full when the profile
        says the member is authorized without sponsorship in the country the question
        names (else the job's). Anything else is asked. Seen live: the question parked an
        India application although the profile answers it."""
        if not _WORK_RIGHTS.search(question.text):
            return None
        where = (country_in(question.text) or country or "").upper()
        auth = next((w for w in self.profile.work_authorization if w.country == where), None)
        if auth is None or not auth.authorized or auth.needs_sponsorship:
            return None
        if not question.options:
            return "Full"
        full = [o for o in question.options if _norm(o).startswith("full")]
        return full[0] if len(full) == 1 else None

    def _commutes_to_a_target_city(self, text: str) -> bool:
        """True for "are you comfortable commuting to <city> / working from the office in
        <city>" when the member opted in (standing answer :data:`COMMUTE_TO_TARGET_CITIES`)
        and every city the question names is one of their searched cities. A question
        naming no city, or another city, is asked (seen live: "commute to Gurgaon, 5 days
        a week" parked a LinkedIn application although Gurugram is a target city)."""
        opted_in = self.profile.standing_answers.get(COMMUTE_TO_TARGET_CITIES)
        if opted_in is None or not _affirmative(opted_in) or not self.target_cities:
            return False
        if not _COMMUTE.search(text):
            return False
        resolver = LocationResolver()
        named = {fold(loc.city) for loc in resolver.find_in_text(text) if loc.city}
        return bool(named) and named <= resolver.target_cities(self.target_cities)

    def _default_skill_years(self) -> float | None:
        """The member's own answer to "years of experience with <skill>" when the fact
        bank records no years for that skill: the standing answer
        :data:`DEFAULT_SKILL_YEARS`, set only by the member. Without it (or when it is
        not a number) the question is asked, never guessed (ON9, BF11)."""
        raw = self.profile.standing_answers.get(DEFAULT_SKILL_YEARS)
        if raw is None:
            return None
        try:
            years = float(raw)
        except ValueError:
            return None
        return years if 0 <= years <= 50 else None

    def _eeo_standing(self, text: str, *, suffix: str = "") -> str | None:
        for name in ("gender", "race", "ethnicity", "veteran", "disability", "orientation"):
            if name in text.casefold() or (name == "race" and "racial" in text.casefold()):
                value = self.profile.standing_answers.get(f"eeo_{name}{suffix}")
                if value is not None:
                    return value
        return self.profile.standing_answers.get(f"eeo_default{suffix}")

    def _field_value(
        self, field: FieldKey, question: ScreeningQuestion, country: str | None
    ) -> tuple[AnswerSource, AnswerValue] | None:
        text = question.text
        profile = self.profile
        if field is FieldKey.NOTICE_PERIOD:
            days = profile.notice_period_days
            if days is None:
                return None
            if days == 0:
                # Seen live: "0 days" fits no option; "Immediately" is the same answer.
                now = next((o for o in question.options if _IMMEDIATE.search(o)), None)
                if now is not None:
                    return AnswerSource.PROFILE, now
            if _yes_no(question.options):
                # Seen live: "Notice Period- 30 days" (Yes / No) parked although the
                # profile says 0 days. Yes when the member's notice fits the limit named.
                limit = _notice_limit_days(text)
                return None if limit is None else (AnswerSource.CONVERTED, days <= limit)
            lowered = text.casefold()
            if "month" in lowered:
                return AnswerSource.CONVERTED, round(days_to_months(days), 1)
            if "week" in lowered:
                return AnswerSource.CONVERTED, round(days_to_weeks(days), 1)
            if question.field_type is FieldType.NUMBER or "day" in lowered:
                return AnswerSource.PROFILE, float(days)
            return AnswerSource.PROFILE, f"{days} days"
        if field is FieldKey.RELOCATION:
            return AnswerSource.PROFILE, profile.willing_to_relocate
        if field is FieldKey.CURRENT_CITY:
            city = profile.contact.city
            if city is None:
                return None
            if _yes_no(question.options):
                # Seen live: "current location should be <city>" (Yes / No) parked.
                lives = _lives_in_named_city(text, city)
                return None if lives is None else (AnswerSource.PROFILE, lives)
            return AnswerSource.PROFILE, city
        if field in {FieldKey.CURRENT_PAY, FieldKey.EXPECTED_PAY}:
            salary = profile.current_pay if field is FieldKey.CURRENT_PAY else profile.expected_pay
            return None if salary is None else self._pay(salary, question, country)
        if field is FieldKey.TOTAL_EXPERIENCE:
            years = self._total_years()
            return None if years is None else (AnswerSource.FACT_BANK, years)
        if field is FieldKey.SKILL_EXPERIENCE:
            years = self._skill_years(text)
            return None if years is None else (AnswerSource.FACT_BANK, years)
        return None

    def _pay(
        self, salary: Salary, question: ScreeningQuestion, country: str | None
    ) -> tuple[AnswerSource, AnswerValue] | None:
        text = question.text.casefold()
        pack = pack_for(country)
        wants_lakhs = bool(re.search(r"\b(lakh|lakhs|lpa|lacs?)\b", text)) or (
            pack is not None and pack.salary_style is SalaryStyle.LAKHS and "ctc" in text
        )
        interval = (
            SalaryInterval.MONTH
            if re.search(r"\b(month|monthly|per month|pm)\b", text)
            else SalaryInterval.YEAR
        )
        currency = (
            "INR" if wants_lakhs else _currency_in(text) or currency_for(country) or salary.currency
        )
        converted = self.converter.salary_in(salary, currency, interval)
        if converted is None:
            return None
        low, high = converted
        value = low if low is not None else high
        if value is None:
            return None
        source = (
            AnswerSource.CONVERTED
            if (currency != salary.currency or interval is not salary.interval or wants_lakhs)
            else AnswerSource.PROFILE
        )
        if wants_lakhs:
            lakhs = format_lakhs(value)
            return source, float(lakhs) if question.field_type is FieldType.NUMBER else lakhs
        rounded = float(round(value))
        if question.field_type is FieldType.NUMBER:
            return source, rounded
        return source, f"{rounded:,.0f} {currency}"

    def _today(self) -> date:
        return self.reference_date or datetime.now(UTC).date()

    def _total_years(self) -> float | None:
        if self.fact_bank is None:
            return None
        months: set[tuple[int, int]] = set()
        today = self._today()
        for item in self.fact_bank.items:
            if item.kind is not FactKind.ROLE or item.start is None:
                continue
            if "intern" in item.text.casefold():
                continue
            sy, sm = int(item.start[:4]), int(item.start[5:7]) if len(item.start) == 7 else 1
            end = item.end or "present"
            ey, em = (
                (today.year, today.month)
                if end == "present"
                else (int(end[:4]), int(end[5:7]) if len(end) == 7 else 12)
            )
            y, m = sy, sm
            while (y, m) <= (ey, em):
                months.add((y, m))
                y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        if not months:
            return None
        return float(math.floor(len(months) / 12))

    def _primary_skills(self, question: ScreeningQuestion) -> AnswerValue | None:
        """ "Primary skills" / "Key skills" from the fact bank's skills, most years first
        (seen live: a Ceipal form's required "Primary Skills" parked two jobs). Free text
        gets the top skills; a single choice the listed skill the member is strongest
        in; a multiple choice every listed skill the member has. Only skills the fact
        bank records, never one it does not (ON9)."""
        if self.fact_bank is None or not _PRIMARY_SKILLS.search(question.text):
            return None
        ranked: dict[str, tuple[float, str]] = {}
        for item in self.fact_bank.items:
            if item.kind is FactKind.SKILL:
                key = canonical_skill(_unversioned(item.text))
                years = float(item.years) if item.years is not None else 0.0
                if key not in ranked or years > ranked[key][0]:
                    ranked[key] = (years, _unversioned(item.text))
        if not ranked:
            return None
        order = sorted(ranked, key=lambda k: -ranked[k][0])
        if not question.options:
            return ", ".join(ranked[k][1] for k in order[:_TOP_SKILLS])
        listed = {canonical_skill(_unversioned(o)): o for o in question.options}
        mine = [listed[k] for k in order if k in listed]
        if not mine:
            return None
        if question.field_type is FieldType.MULTISELECT:
            return mine
        return mine[0]

    def _skill_years(self, text: str) -> float | None:
        """Years with a named skill: only when the fact bank records them (ON9). A
        versioned skill counts for the skill itself ("Java 21" answers "Java")."""
        if self.fact_bank is None:
            return None
        skills = [i for i in self.fact_bank.items if i.kind is FactKind.SKILL]
        known: dict[str, float] = {}
        for item in skills:
            if item.years is not None:
                key = canonical_skill(_unversioned(item.text))
                known[key] = max(known.get(key, 0.0), float(item.years))
        if not known:
            return None
        names = [n for i in skills for n in dict.fromkeys((i.text, _unversioned(i.text)))]
        mentioned = {
            canonical_skill(_unversioned(m)) for m in find_terms(text, Vocabulary.from_names(names))
        }
        if not mentioned:
            return _family_years(text, known)
        if len(mentioned) != 1:
            return None
        years = known.get(next(iter(mentioned)))
        return None if years is None else float(years)


_NOW = r"(?:\s*\(\s*(?:current|present)\s*\))?"
"""An optional "(current)" after a bare label (seen live: "Job Title (current)")."""
_CURRENT_COMPANY = re.compile(
    r"\b(?:current|present|latest|most recent)(?: or (?:most recent|latest|last|previous|past))?"
    r" (?:company|employer|organi[sz]ation)\b|"
    rf"^(?:company|employer|organi[sz]ation)(?: name)?{_NOW}$",
    re.IGNORECASE,
)
_CURRENT_TITLE = re.compile(
    rf"\bcurrent (?:job )?(?:title|designation|position)\b|^(?:job )?title{_NOW}$|^designation{_NOW}$",
    re.IGNORECASE,
)
_PRESENT = frozenset({"", "present", "current", "now"})

_CONTACT_WORDINGS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^(?:legal |your )?(?:given names?(?:\(s\))?|first names?|forenames?)$"),
        "first_name",
    ),
    (re.compile(r"^(?:your )?preferred (?:first |given )?name$"), "preferred_name"),
    (re.compile(r"^(?:legal |your )?(?:family name|surname|last name)$"), "last_name"),
    (re.compile(r"^(?:legal |your )?full name$|^name$|^your name$"), "full_name"),
    (
        re.compile(
            r"^(?:primary |mobile |cell |contact |your )?(?:phone|mobile)(?: number| no\.?)?$"
        ),
        "phone",
    ),
    (re.compile(r"^(?:e-?mail|email address|your email)$"), "email"),
    (
        re.compile(r"^(?:your )?linked ?in(?: profile)?(?: url| link| profile url)?$"),
        "linkedin_url",
    ),
    (re.compile(r"^(?:your )?github(?: profile)?(?: url| link)?$"), "github_url"),
    (
        re.compile(
            r"^(?:your )?(?:online |personal )?(?:portfolio|website)(?: website)?(?: url| link)?$"
        ),
        "portfolio_url",
    ),
)
_ASKING = re.compile(r"^(?:please )?(?:enter|provide|share|add|paste) (?=your )")
"""A polite request before a bare label ("Please enter your online portfolio URL")."""


def contact_key(text: str) -> str | None:
    """The contact field a bare label asks for, by the site's own wording ("Given
    Name(s)", "Family Name", "Phone Number"). Seen live: the model looked these up by
    the page's label, not the adapters' canonical keys, and three jobs parked as if the
    profile had no name or phone. Only a whole label matches: "Emergency contact phone"
    or "Manager's name" is not the member's."""
    label = _ASKING.sub("", " ".join(text.split()).strip(" :*?.").casefold())
    for pattern, key in _CONTACT_WORDINGS:
        if pattern.match(label):
            return key
    return None


_WORKED_THERE = re.compile(
    r"\b(?:have|did|were)\s+you\b.*?(?:\bworked\b.*?\b(?:at|for|in)|"
    r"\b(?:employed|hired|been an? employee)\b.*?\b(?:by|at|for|in|with))"
    r"\s+(?!(?:an?|any|some)\s)(?P<org>[^?]+?)\??$"
    r"|\b(?:are|were) you an? (?:former|ex|previous|past)[- ](?P<org2>.+?) employee\b"
    r"|\b(?:former|ex|previous|past)[- ]?employees? (?:of|at|with)\s+(?P<org3>[^?]+?)\??$",
    re.IGNORECASE,
)
_NOT_THE_MEMBER = re.compile(
    r"\b(?:relatives?|family|friends?|spouse|partner|parents?|siblings?|know (?:any|some)one|"
    r"referr\w*|referred)\b",
    re.IGNORECASE,
)
"""A question about someone else ("Do you have relatives who are former employees of
<Company>?"): not answered from the member's own roles."""
_GROUP_TAIL = re.compile(
    r"\b(?:or|and)?\s*(?:any\s+(?:of\s+)?)?(?:its|their|the|any|an?)?\s*(?:\w+\s+){0,2}"
    r"(?:affiliates?|affiliated companies|subsidiar\w*|group companies|entities|brands)\b.*$",
    re.IGNORECASE,
)
_ORG_SPLIT = re.compile(r",|/|&|\bor\b|\band\b", re.IGNORECASE)
_ORG_NOISE = re.compile(
    r"\b(?:inc|ltd|llc|limited|corp|corporation|group|plc|pvt|private|the)\b\.?", re.I
)


def _org(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9&+]+", " ", _ORG_NOISE.sub(" ", name.casefold())).split())


def _same_employer(named: str, company: str) -> bool:
    """Whether a company the question names is ``company``: whole words only, so
    "Intel" is never "Intelligent Systems"."""
    return bool(named and company) and (
        f" {named} " in f" {company} " or f" {company} " in f" {named} "
    )


def worked_there_answer(question: ScreeningQuestion, fact_bank: FactBank | None) -> bool | None:
    """ "Have you previously been employed by <Company>?" / "Are you a former <Company>
    employee?" / "Are you a former employee of <Company>, <Parent> or any affiliate?":
    Yes exactly when a role in the fact bank was at one of the companies named, else No.
    None without roles in the fact bank, or for a question about someone else (then it
    is asked). Seen live: jobs parked on it though the resume lists every employer."""
    if fact_bank is None or not _yes_no(question.options or ["Yes", "No"]):
        return None
    text = " ".join(question.text.split())
    match = _WORKED_THERE.search(text)
    if match is None or _NOT_THE_MEMBER.search(text):
        return None
    raw = match.group("org") or match.group("org2") or match.group("org3") or ""
    named = [_org(part) for part in _ORG_SPLIT.split(_GROUP_TAIL.sub("", raw))]
    named = [n for n in named if len(n) >= 2]
    roles = [item for item in fact_bank.items if item.kind is FactKind.ROLE]
    if not named or not roles:
        return None
    skills = {_org(i.text) for i in fact_bank.items if i.kind is FactKind.SKILL}
    if any(n in skills for n in named):
        return None  # "worked for FastAPI ..." names a skill, not an employer
    for item in roles:
        company = _org(item.text.rpartition(",")[2])
        if any(_same_employer(n, company) for n in named):
            return True
    return False


_PREFERRED_PLACE = re.compile(
    r"\bpreferred (?:work |job |office |base |joining )?(?:locations?|city|cities|offices?)\b|"
    r"\b(?:location|office|city) preferences?\b|"
    r"\blocations?(?:\s*\(s\))? (?:to which you are|you are|you're) apply\w*|"
    r"\b(?:which|what) (?:office|location|city)(?:\s*\(s\))?\b.*\b(?:prefer\w*|apply\w*|like|want)\b|"
    r"\bwhere would you (?:like|prefer) to (?:work|be based)\b",
    re.IGNORECASE,
)


def preferred_location_answer(
    question: ScreeningQuestion, preferred_cities: Sequence[str]
) -> AnswerValue | None:
    """ "Preferred location" / "the location(s) to which you are applying": the member's
    preferred cities. Free text gets the first; a dropdown the option of the first
    preferred city that names exactly one option (metro names and old names count:
    Gurgaon is Gurugram); a multiple choice every option a preferred city names. None
    without preferred cities or when no option is one of them (then it is asked or, as a
    preference, chosen per ADR-0012). Seen live: a careers site's required "location(s)
    to which you are applying" parked an application."""
    cities = [c.strip() for c in preferred_cities if c.strip()]
    if not cities or not _PREFERRED_PLACE.search(question.text):
        return None
    kind = question.field_type
    if not question.options:
        return cities[0] if kind in {FieldType.TEXT, FieldType.TEXTAREA} else None
    resolver = LocationResolver()
    named = [
        (option, {fold(loc.city) for loc in resolver.find_in_text(option) if loc.city})
        for option in question.options
    ]
    picks: list[str] = []
    for city in cities:
        wanted = resolver.target_cities([city])
        hits = [o for o, found in named if found & wanted and o not in picks]
        if kind is FieldType.MULTISELECT:
            picks.extend(hits)
        elif len(hits) == 1:
            return hits[0]
    return picks or None if kind is FieldType.MULTISELECT else None


_MIN_AGE = re.compile(
    r"\b(?:at least|over|older than|above)\s+(?P<n>1[6-9]|2[01])\b(?:\s*\+)?(?:\s*years?)?"
    r"|\b(?P<m>1[6-9]|2[01])\s*(?:years?(?: of age)?|yrs?)?\s*(?:or|and) (?:older|above|over)\b",
    re.IGNORECASE,
)
_UNDER_AGE = re.compile(
    r"\bare you (?:currently )?(?:under|below|younger than|less than)\s+(?:the age of\s+)?"
    r"(?:1[6-9]|2[01])\b",
    re.IGNORECASE,
)
"""The same question asked the other way round ("Are you under 18 years of age?"):
seen live on a careers site, parked although the fact bank shows an adult."""


def minimum_age_answer(question: ScreeningQuestion, fact_bank: FactBank | None) -> bool | None:
    """ "Are you at least 16 / 18 years of age?": Yes for a member whose fact bank shows a
    completed degree or a job (an adult), at most 21 years asked; "Are you under 18?" is
    No for the same member. None otherwise."""
    if fact_bank is None:
        return None
    under = bool(_UNDER_AGE.search(question.text))
    if not under and not _MIN_AGE.search(question.text):
        return None
    if not re.search(r"\bage\b|\bold(?:er)?\b|\byears?\b", question.text, re.IGNORECASE):
        return None
    adult = any(item.kind in {FactKind.ROLE, FactKind.EDUCATION} for item in fact_bank.items)
    return (not under) if adult else None


def current_role(fact_bank: FactBank | None) -> tuple[str, str] | None:
    """``(title, company)`` of the member's current role in the fact bank: a role with
    no end date that is not an internship, the latest started. None when there is no
    current role or its text is not "Title, Company" (then the question is asked)."""
    if fact_bank is None:
        return None
    current = [
        item
        for item in fact_bank.items
        if item.kind is FactKind.ROLE
        and (item.end or "").strip().casefold() in _PRESENT
        and "intern" not in item.text.casefold()
    ]
    if not current:
        return None
    latest = max(current, key=lambda item: item.start or "")
    title, comma, company = latest.text.rpartition(",")
    if not comma or not title.strip() or not company.strip():
        return None
    return title.strip(), company.strip()


def current_role_answer(
    question: ScreeningQuestion, key: str, fact_bank: FactBank | None
) -> str | None:
    """The current company or job title from the fact bank's current role (seen live:
    "Current Company" and "Job Title" parked every application that asked, though the
    resume says it). By the canonical keys the tier-1 adapters emit, else by wording."""
    text = " ".join(question.text.split()).strip(" :*?")
    wants_company = key == "current_company" or bool(_CURRENT_COMPANY.search(text))
    wants_title = key == "current_title" or bool(_CURRENT_TITLE.search(text))
    if wants_company == wants_title:  # neither, or a question naming both
        return None
    role = current_role(fact_bank)
    if role is None:
        return None
    title, company = role
    return company if wants_company else title


_VERSION = re.compile(r"[\s-]*v?\d+(?:\.\d+)*\+?$", re.IGNORECASE)
_IMMEDIATE = re.compile(
    r"\bimmediate(?:ly)?\b|\b0\s*(?:days?|weeks?|months?)\b|\bno notice\b",
    re.IGNORECASE,
)

_PERIOD = re.compile(r"(\d+(?:\.\d+)?)\s*(day|week|month)s?\b", re.IGNORECASE)
_UNIT_DAYS = {"day": 1.0, "week": 7.0, "month": 30.0}
_NOT_A_LIMIT = re.compile(
    r"\b(?:more than|above|over|greater|longer|exceed\w*|beyond|at least|minimum|between)\b|"
    r"\d\s*(?:-|to)\s*\d",
    re.IGNORECASE,
)
_AREA = re.compile(r"\b(?:ncr|region|near(?:by)?|around|area|state|district|km)\b", re.IGNORECASE)


def _yes_no(options: Sequence[str]) -> bool:
    """True when the options are a Yes / No choice."""
    return _option_for(True, options) is not None and _option_for(False, options) is not None


def _notice_limit_days(text: str) -> float | None:
    """The upper limit a notice-period question names ("Notice period - 30 days", "join
    within 2 weeks"), in days; None for anything else: no single period, a range, or a
    minimum ("more than 30 days"), which are asked."""
    if _NOT_A_LIMIT.search(text):
        return None
    found = _PERIOD.findall(text)
    if len(found) != 1:
        return None
    number, unit = found[0]
    return float(number) * _UNIT_DAYS[unit.casefold()]


def _lives_in_named_city(text: str, city: str) -> bool | None:
    """For "is your current location <city>?": whether the member's current city is the
    one the question names; None (asked) when it names no city it can place, or an area
    rather than a city ("Delhi NCR", "near Pune")."""
    if _AREA.search(text):
        return None
    resolver = LocationResolver()
    named = {fold(loc.city) for loc in resolver.find_in_text(text) if loc.city}
    home = {fold(loc.city) for loc in resolver.find_in_text(city) if loc.city}
    if not named or len(home) != 1:
        return None
    return home <= named


def _unversioned(name: str) -> str:
    """A skill's name without a trailing version: "Java 21" -> "Java", "C++17" ->
    "C++", "Python 3.11" -> "Python"."""
    base = _VERSION.sub("", name).strip()
    return base or name


_SKILL_FAMILIES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(r"\b(?:databases?|rdbms|dbms|data\s?stores?|sql databases?)\b", re.I),
        (
            "SQL",
            "MySQL",
            "PostgreSQL",
            "Postgres",
            "Oracle",
            "SQL Server",
            "MariaDB",
            "SQLite",
            "MongoDB",
            "Redis",
            "Cassandra",
            "DynamoDB",
            "Elasticsearch",
            "StarRocks",
            "ClickHouse",
            "Snowflake",
            "CockroachDB",
            "Neo4j",
        ),
    ),
    (
        re.compile(r"\bcloud(?:\s+(?:platforms?|computing|services|providers?))?\b", re.I),
        ("AWS", "GCP", "Google Cloud", "Azure"),
    ),
    (
        re.compile(r"\bcontaineri[sz]ation\b|\bcontainers?\b", re.I),
        ("Docker", "Kubernetes", "Podman"),
    ),
    (
        re.compile(r"\bmessag(?:ing|e (?:queues?|brokers?))\b|\bevent streaming\b", re.I),
        ("Kafka", "RabbitMQ", "SQS", "Pub/Sub", "ActiveMQ"),
    ),
)
"""Skill families a question may ask about by name ("years with databases"): the
answer is the most years the fact bank records for any skill of the family (ON9), never
more than for one of them."""


def _family_years(text: str, known: dict[str, float]) -> float | None:
    """Years with a skill family named in ``text`` (see :data:`_SKILL_FAMILIES`)."""
    for pattern, members in _SKILL_FAMILIES:
        if not pattern.search(text):
            continue
        years = [known[c] for m in members if (c := canonical_skill(m)) in known]
        return float(max(years)) if years else None
    return None


def _currency_in(text: str) -> str | None:
    for code, pattern in (
        ("INR", r"\b(inr|rupees?)\b|\u20b9"),
        ("USD", r"\b(usd|dollars?)\b|\$"),
        ("GBP", r"\b(gbp|pounds?)\b|\u00a3"),
        ("EUR", r"\b(eur|euros?)\b|\u20ac"),
    ):
        if re.search(pattern, text, re.I):
            return code
    return None
