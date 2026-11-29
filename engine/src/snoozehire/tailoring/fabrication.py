"""The machine fabrication check (C3, S2, BF8, QA1, PR-1).

Every :class:`~snoozehire.contracts.resume.TailoredLine` cites fact-bank IDs. This check
verifies, mechanically and without any model, that each line is supported by the facts
it cites. A line fails when it:

* cites an ID that is not in the bank (``unknown_fact_id``);
* shares too few words with its facts to be a rewording of them (``unmapped_line``);
* names a skill its facts do not contain (``new_skill``), a number they do not contain
  (``new_metric``), a seniority or job title they do not contain (``new_title``) or a
  year or month they do not contain (``new_date``);
* changes the text of a locked fact (titles, metrics, dates that must be reproduced
  verbatim; ``altered_locked_fact``);
* uses an inflating word from the banned list that the facts themselves do not use
  (``banned_word``).

The supporting text of a line is the text, skills and dates of every fact it cites,
plus the parents of those facts (so a bullet may name its own role's company).

The check never raises for content problems (it returns violations); it raises
:class:`~snoozehire.contracts.errors.MemberScopeViolation` when the resume and the bank
belong to different members (TM2). :func:`ensure_truthful` turns a failed check into
:class:`~snoozehire.contracts.errors.FabricationDetected` for callers that must stop.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from snoozehire.contracts.errors import FabricationDetected, MemberScopeViolation
from snoozehire.contracts.resume import (
    FabricationCheck,
    FabricationChecker,
    FabricationViolation,
    FabricationViolationKind,
    FactBank,
    FactBankItem,
    FactKind,
    TailoredResume,
)
from snoozehire.scoring.terms import (
    Vocabulary,
    canonical_skill,
    contains_any,
    contains_term,
    content_tokens,
    find_terms,
    fold,
)

__all__ = [
    "DEFAULT_BANNED_WORDS",
    "MachineFabricationChecker",
    "ensure_truthful",
    "extract_numbers",
    "violation_feedback",
]

_V = FabricationViolationKind

DEFAULT_BANNED_WORDS: tuple[str, ...] = (
    "expert",
    "guru",
    "ninja",
    "rockstar",
    "rock star",
    "wizard",
    "world class",
    "best in class",
    "industry leading",
    "visionary",
    "thought leader",
    "unparalleled",
    "unmatched",
    "renowned",
    "award winning",
    "cutting edge",
    "state of the art",
    "game changer",
    "game changing",
    "revolutionary",
    "synergy",
    "10x",
    "mastery",
    "master of",
)
"""Inflating words a tailored line may only use when the member's own facts use them
(BF8). Extend per member with ``extra_banned``."""

_LABEL_WORDS = frozenset(
    {
        "skill",
        "skills",
        "language",
        "languages",
        "framework",
        "frameworks",
        "tool",
        "tools",
        "database",
        "databases",
        "cloud",
        "technologies",
        "technology",
        "platform",
        "platforms",
        "other",
        "core",
        "technical",
    }
)

_SENIORITY = r"senior|sr|staff|principal|lead|head|chief|junior|jr|associate|distinguished|founding"
_ROLE_NOUN = (
    r"engineer|developer|scientist|architect|manager|analyst|programmer|designer|"
    r"consultant|sde|swe|administrator|researcher"
)
_TITLE_PHRASE = re.compile(
    rf"(?<![a-z0-9])(?P<word>{_SENIORITY})\.?\s+(?:[a-z0-9+#.]+\s+){{0,3}}?(?:{_ROLE_NOUN})s?(?![a-z0-9])"
)
_TITLE_WORDS = re.compile(
    r"(?<![a-z0-9])(?P<word>tech lead|team lead|engineering manager|director|vice president|"
    r"vp|cto|ceo|cfo|coo|co founder|founder|head of|intern|architect)(?![a-z0-9])"
)

_NUMBER = re.compile(
    r"(?<![A-Za-z0-9.])\$?(?P<num>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>%|x(?![a-z])|k(?![a-z])|mm(?![a-z])|m(?![a-z])|b(?![a-z])|million|billion|thousand|lakhs?|crores?)?"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?<!\d)(19[5-9]\d|20\d{2})(?!\d)")
_MONTH_YEAR = re.compile(
    r"(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(19[5-9]\d|20\d{2})(?!\d)"
)
_MONTH_NUM = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
_SCALE = {
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "mm": 1e6,
    "million": 1e6,
    "b": 1e9,
    "billion": 1e9,
    "lakh": 1e5,
    "lakhs": 1e5,
    "crore": 1e7,
    "crores": 1e7,
}


def extract_numbers(text: str) -> set[tuple[str, float]]:
    """Every number in ``text`` as ``(kind, value)``: kind is ``percent``, ``times`` or
    ``plain`` (scaled: ``2k`` and ``2,000`` are both 2000). Four-digit years are left to
    the date check."""
    found: set[tuple[str, float]] = set()
    for match in _NUMBER.finditer(text):
        raw = match.group("num").replace(",", "")
        unit = (match.group("unit") or "").lower()
        value = float(raw)
        if not unit and "," not in match.group("num") and _YEAR.fullmatch(raw):
            continue
        if unit == "%":
            found.add(("percent", value))
        elif unit == "x":
            found.add(("times", value))
        else:
            found.add(("plain", value * _SCALE.get(unit, 1.0)))
    return found


def _dates_of(text: str, items: Iterable[FactBankItem]) -> tuple[set[str], set[tuple[int, int]]]:
    folded = fold(text)
    years = set(_YEAR.findall(text))
    months = {(int(y), _MONTH_NUM[m[:3]]) for m, y in _MONTH_YEAR.findall(folded)}
    for item in items:
        for point in (item.start, item.end):
            if point and point != "present":
                years.add(point[:4])
                if len(point) == 7:
                    months.add((int(point[:4]), int(point[5:7])))
    return years, months


def _strip_label(text: str) -> str:
    head, sep, tail = text.partition(":")
    if sep and 0 < len(head.split()) <= 3:
        return tail
    return text


@dataclass(frozen=True, slots=True)
class _Support:
    raw: str
    folded: str
    tokens: frozenset[str]
    skills: frozenset[str]
    years: frozenset[str]
    months: frozenset[tuple[int, int]]
    numbers: frozenset[tuple[str, float]]


def _point(value: str, today: date, *, end: bool) -> tuple[int, int]:
    if value == "present":
        return today.year, today.month
    if len(value) == 7:
        return int(value[:4]), int(value[5:7])
    return int(value[:4]), 12 if end else 1


def _duration_years(item: FactBankItem, today: date) -> float | None:
    """Length of a dated fact in years (``2022-07`` to ``present``), or None."""
    if item.start is None:
        return None
    start = _point(item.start, today, end=False)
    stop = _point(item.end or "present", today, end=True)
    months = (stop[0] - start[0]) * 12 + (stop[1] - start[1]) + 1
    return max(months, 0) / 12.0


def _derived_numbers(items: Sequence[FactBankItem], today: date) -> set[tuple[str, float]]:
    """Numbers a line may truthfully state that are not written in the fact text: a
    skill's years of use (ON9) and how long dated roles lasted, alone or summed."""
    found: set[tuple[str, float]] = set()

    def add_years(value: float) -> None:
        found.add(("plain", round(value, 1)))
        if value >= 1:
            found.add(("plain", float(math.floor(value))))
            found.add(("plain", float(math.floor(value + 0.5))))

    for item in items:
        if item.years is not None:
            add_years(item.years)
    durations = [d for d in (_duration_years(i, today) for i in items) if d is not None]
    for value in durations:
        add_years(value)
    if len(durations) > 1:
        add_years(sum(durations))
    return found


def _support(items: Sequence[FactBankItem], today: date) -> _Support:
    raw = "\n".join([*(i.text for i in items), *(s for i in items for s in i.skills)])
    years, months = _dates_of(raw, items)
    skills = {canonical_skill(s) for i in items for s in i.skills}
    skills |= {canonical_skill(i.text) for i in items if i.kind is FactKind.SKILL}
    return _Support(
        raw=raw,
        folded=fold(raw),
        tokens=frozenset(content_tokens(raw)),
        skills=frozenset(skills),
        years=frozenset(years),
        months=frozenset(months),
        numbers=frozenset(extract_numbers(raw) | _derived_numbers(items, today)),
    )


_DATE_WORDS = frozenset(
    {
        *(m for m in _MONTH_NUM),
        "january",
        "february",
        "march",
        "april",
        "june",
        "july",
        "august",
        "september",
        "sept",
        "october",
        "november",
        "december",
        "present",
        "current",
        "now",
        "today",
    }
)


_NUMERIC_TOKEN = re.compile(r"^\$?\d[\d.,]*(?:%|x|k|m|mm|b|\+)?$")
_DURATION_WORDS = frozenset({"year", "yr", "yrs", "month", "mo", "mos"})


def _checked_elsewhere(token: str) -> bool:
    """Dates and numbers have their own checks, so they do not count for word overlap."""
    return (
        token in _DATE_WORDS
        or token in _DURATION_WORDS
        or _YEAR.fullmatch(token) is not None
        or _NUMERIC_TOKEN.fullmatch(token) is not None
    )


class MachineFabricationChecker:
    """Implements :class:`~snoozehire.contracts.resume.FabricationChecker` (C3, BF8, QA1).

    ``min_overlap`` is the share of a line's content words that must come from its cited
    facts (rewording is allowed, new content is not). ``banned_words`` replaces
    :data:`DEFAULT_BANNED_WORDS`; ``extra_banned`` adds to it. ``vocabulary`` adds skills
    to look for on top of the built-in table, the bank's skills and the resume's
    target keywords. ``allowed_words`` are words that carry no claim and may appear
    without support (salutations in a cover letter, the target company's name).
    ``reference_date`` is "today" for roles that end in ``present`` (defaults to the
    current UTC date at check time).
    """

    def __init__(
        self,
        *,
        min_overlap: float = 0.5,
        banned_words: Iterable[str] | None = None,
        extra_banned: Iterable[str] = (),
        vocabulary: Vocabulary | None = None,
        allowed_words: Iterable[str] = (),
        reference_date: date | None = None,
    ) -> None:
        if not 0.0 <= min_overlap <= 1.0:
            msg = "min_overlap must be between 0 and 1"
            raise ValueError(msg)
        self.min_overlap = min_overlap
        self.allowed_tokens: frozenset[str] = frozenset(
            t for w in allowed_words for t in content_tokens(w)
        )
        self.reference_date = reference_date
        words = DEFAULT_BANNED_WORDS if banned_words is None else tuple(banned_words)
        self.banned_words: tuple[str, ...] = tuple(
            dict.fromkeys(fold(w) for w in (*words, *extra_banned) if fold(w))
        )
        self._extra_vocabulary = vocabulary

    # ------------------------------------------------------------------ public API

    def check(self, resume: TailoredResume, fact_bank: FactBank) -> FabricationCheck:
        """Return the check result; never raises for content problems (C3)."""
        if resume.member_id != fact_bank.member_id:
            msg = "the resume and the fact bank belong to different members"
            raise MemberScopeViolation(msg)
        vocabulary = self._vocabulary(resume, fact_bank)
        by_id = {item.id: item for item in fact_bank.items}
        violations: list[FabricationViolation] = []
        if resume.fact_bank_version != fact_bank.version:
            violations.append(
                FabricationViolation(
                    kind=_V.UNKNOWN_FACT_ID,
                    line="",
                    detail=f"resume was built from fact bank v{resume.fact_bank_version}, "
                    f"checked against v{fact_bank.version}",
                )
            )
        today = self.reference_date or datetime.now(UTC).date()
        whole_bank = _support(fact_bank.items, today)
        for section in resume.sections:
            violations.extend(self._check_heading(section.name, whole_bank, vocabulary))
            for line in section.lines:
                violations.extend(
                    self._check_line(line.text, line.fact_ids, by_id, vocabulary, today)
                )
        return FabricationCheck(passed=not violations, violations=violations)

    # ------------------------------------------------------------------ helpers

    def _vocabulary(self, resume: TailoredResume, bank: FactBank) -> Vocabulary:
        vocabulary = Vocabulary.builtin().merged(
            Vocabulary.from_names([*bank.skills(), *resume.target_keywords])
        )
        if self._extra_vocabulary is not None:
            vocabulary = vocabulary.merged(self._extra_vocabulary)
        return vocabulary

    def _check_heading(
        self, name: str, bank: _Support, vocabulary: Vocabulary
    ) -> list[FabricationViolation]:
        out: list[FabricationViolation] = []
        for skill in sorted(find_terms(name, vocabulary)):
            if not self._skill_supported(skill, vocabulary, bank):
                out.append(
                    FabricationViolation(
                        kind=_V.NEW_SKILL, line=name, detail=f"heading names {skill!r}"
                    )
                )
        out.extend(self._banned(name, bank))
        return out

    def _check_line(
        self,
        text: str,
        fact_ids: Sequence[str],
        by_id: dict[str, FactBankItem],
        vocabulary: Vocabulary,
        today: date,
    ) -> list[FabricationViolation]:
        out = [
            FabricationViolation(kind=_V.UNKNOWN_FACT_ID, line=text, detail=f"cites {fid!r}")
            for fid in fact_ids
            if fid not in by_id
        ]
        cited = [by_id[fid] for fid in fact_ids if fid in by_id]
        if not cited:
            return out
        parents = [
            by_id[item.parent_id]
            for item in cited
            if item.parent_id is not None and item.parent_id in by_id
        ]
        support = _support([*cited, *parents], today)
        out.extend(self._overlap(text, support))
        out.extend(self._skills(text, support, vocabulary))
        out.extend(self._metrics(text, support))
        out.extend(self._dates(text, support))
        out.extend(self._titles(text, support))
        out.extend(self._locked(text, cited))
        out.extend(self._banned(text, support))
        return out

    def _overlap(self, text: str, support: _Support) -> list[FabricationViolation]:
        tokens = [
            t
            for t in content_tokens(_strip_label(text))
            if t not in _LABEL_WORDS and t not in self.allowed_tokens and not _checked_elsewhere(t)
        ]
        if not tokens:
            return []
        share = sum(1 for t in tokens if t in support.tokens) / len(tokens)
        if share >= self.min_overlap:
            return []
        detail = f"only {share:.0%} of its words come from the cited facts"
        return [FabricationViolation(kind=_V.UNMAPPED_LINE, line=text, detail=detail)]

    @staticmethod
    def _skill_supported(skill: str, vocabulary: Vocabulary, support: _Support) -> bool:
        if skill in support.skills:
            return True
        alternatives = dict(vocabulary.items()).get(skill, (skill,))
        return contains_any(support.folded, alternatives) is not None

    def _skills(
        self, text: str, support: _Support, vocabulary: Vocabulary
    ) -> list[FabricationViolation]:
        return [
            FabricationViolation(
                kind=_V.NEW_SKILL, line=text, detail=f"{skill!r} is not in the cited facts"
            )
            for skill in sorted(find_terms(text, vocabulary))
            if not self._skill_supported(skill, vocabulary, support)
        ]

    @staticmethod
    def _metrics(text: str, support: _Support) -> list[FabricationViolation]:
        missing = sorted(extract_numbers(text) - support.numbers)
        return [
            FabricationViolation(
                kind=_V.NEW_METRIC,
                line=text,
                detail=f"number {value:g}{'%' if kind == 'percent' else 'x' if kind == 'times' else ''}"
                " is not in the cited facts",
            )
            for kind, value in missing
        ]

    @staticmethod
    def _dates(text: str, support: _Support) -> list[FabricationViolation]:
        years, months = _dates_of(text, ())
        out = [
            FabricationViolation(kind=_V.NEW_DATE, line=text, detail=f"year {y} is not cited")
            for y in sorted(years - support.years)
        ]
        out.extend(
            FabricationViolation(
                kind=_V.NEW_DATE, line=text, detail=f"month {y}-{m:02d} is not cited"
            )
            for y, m in sorted(months - support.months)
            if str(y) in support.years
        )
        return out

    @staticmethod
    def _titles(text: str, support: _Support) -> list[FabricationViolation]:
        folded = fold(text)
        words = {m.group("word") for m in _TITLE_PHRASE.finditer(folded)}
        words |= {m.group("word") for m in _TITLE_WORDS.finditer(folded)}
        return [
            FabricationViolation(
                kind=_V.NEW_TITLE, line=text, detail=f"title word {word!r} is not in the facts"
            )
            for word in sorted(words)
            if not contains_term(support.folded, word)
        ]

    @staticmethod
    def _locked(text: str, cited: Sequence[FactBankItem]) -> list[FabricationViolation]:
        folded = fold(text)
        return [
            FabricationViolation(
                kind=_V.ALTERED_LOCKED_FACT,
                line=text,
                detail=f"locked fact {item.id!r} must appear verbatim: {item.text!r}",
            )
            for item in cited
            if item.locked and fold(item.text) not in folded
        ]

    def _banned(self, text: str, support: _Support) -> list[FabricationViolation]:
        folded = fold(text)
        return [
            FabricationViolation(kind=_V.BANNED_WORD, line=text, detail=f"uses {word!r}")
            for word in self.banned_words
            if contains_term(folded, word) and not contains_term(support.folded, word)
        ]


def ensure_truthful(
    resume: TailoredResume, fact_bank: FactBank, checker: FabricationChecker | None = None
) -> FabricationCheck:
    """Run the check and raise :class:`FabricationDetected` unless it passes (QA1)."""
    result = (checker or MachineFabricationChecker()).check(resume, fact_bank)
    if not result.passed:
        raise FabricationDetected([f"{v.kind.value}: {v.detail}" for v in result.violations])
    return result


def violation_feedback(check: FabricationCheck, *, limit: int = 20) -> str:
    """Plain-language feedback for a tailoring retry after a failed check (BF8)."""
    if check.passed:
        return ""
    lines = [
        "The previous draft failed the machine fabrication check. Fix every item:",
        *(f"- [{v.kind.value}] {v.detail} (line: {v.line!r})" for v in check.violations[:limit]),
    ]
    if len(check.violations) > limit:
        lines.append(f"- ... and {len(check.violations) - limit} more")
    return "\n".join(lines)
