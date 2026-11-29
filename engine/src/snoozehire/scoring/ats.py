"""The deterministic ATS scorer (C4, C5, C7, BF18).

Pure code, no model and no network: the same resume text, JD extraction and fact bank
always give the same :class:`~snoozehire.contracts.resume.ScoreReport`. It approximates
what an ATS keyword screen does (plain-text keyword and skill coverage, title match,
standard section headings and parseable dates); it is **not** any vendor's real ranker,
which no tool can reproduce (C4).

The weighting idea (keywords, skills, title, sections, dates) follows the open-source
Resume-Matcher project (Apache-2.0); this is an independent implementation, no code was
copied.

BF18: the report lists ``missing_in_master``, the JD keywords missing from this resume
that the member's master fact bank *does* contain. Those are the only truthful targets
for a retry. ``genuine_gaps`` lists required skills absent from the whole fact bank (C7):
when nothing else is missing, the spine stops the loop early.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from snoozehire.contracts.jobs import normalize_title
from snoozehire.contracts.resume import FactBank, JdExtraction, ScoreReport

from .terms import canonical_skill, contains_any, fold, skill_alternatives

__all__ = [
    "DEFAULT_WEIGHTS",
    "SCORER_VERSION",
    "SECTION_ALIASES",
    "DateRange",
    "DeterministicAtsScorer",
    "find_date_ranges",
    "find_headings",
    "master_text",
]

SCORER_VERSION = "1"
"""Bump when scores for the same input change (provenance, C10)."""

DEFAULT_WEIGHTS: dict[str, float] = {
    "keywords": 0.40,
    "skills": 0.30,
    "title": 0.10,
    "sections": 0.10,
    "dates": 0.10,
}
"""Component weights; they are normalised to sum to 1."""

SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "experience": (
        "experience",
        "work experience",
        "professional experience",
        "employment",
        "employment history",
        "work history",
    ),
    "education": ("education", "academic background", "education and training"),
    "skills": (
        "skills",
        "technical skills",
        "core skills",
        "skills and tools",
        "technologies",
        "tech stack",
    ),
}
"""Headings an ATS looks for; all three are expected on an SDE resume."""

_LEVEL_WORDS = frozenset(
    {"senior", "junior", "staff", "principal", "lead", "associate", "intern", "new", "grad"}
)
_LIGATURES = ("\ufb00", "\ufb01", "\ufb02", "\ufb03", "\ufb04", "\ufffd")

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_DATE = r"(?:(?P<{p}m>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<{p}y>\d{{4}})|(?P<{p}nm>\d{{1,2}})/(?P<{p}ny>\d{{4}})|(?P<{p}iy>\d{{4}})-(?P<{p}im>\d{{2}})|(?P<{p}yy>\d{{4}}))"
_RANGE = re.compile(
    rf"(?<![\d/]){_DATE.format(p='s')}\s*(?:-|to)\s*(?:{_DATE.format(p='e')}|(?P<present>present|current|now|today))(?![\d/])"
)


@dataclass(frozen=True, slots=True)
class DateRange:
    """One date range found in resume text, as (year, month) pairs; month 0 = unknown."""

    start: tuple[int, int]
    end: tuple[int, int] | None
    style: str

    def is_valid(self, reference_year: int) -> bool:
        """Start not after end, and years between 1950 and ``reference_year + 1``."""
        years = [self.start[0]] + ([self.end[0]] if self.end else [])
        if any(y < 1950 or y > reference_year + 1 for y in years):
            return False
        if self.end is None:
            return True
        if 0 in (self.start[1], self.end[1]):
            return self.start[0] <= self.end[0]
        return self.start <= self.end


def _pick(match: re.Match[str], prefix: str) -> tuple[tuple[int, int], str] | None:
    groups = match.groupdict()
    if groups.get(f"{prefix}m"):
        return (int(groups[f"{prefix}y"]), _MONTHS[groups[f"{prefix}m"][:3]]), "month-name"
    if groups.get(f"{prefix}nm"):
        return (int(groups[f"{prefix}ny"]), int(groups[f"{prefix}nm"])), "numeric"
    if groups.get(f"{prefix}iy"):
        return (int(groups[f"{prefix}iy"]), int(groups[f"{prefix}im"])), "iso"
    if groups.get(f"{prefix}yy"):
        return (int(groups[f"{prefix}yy"]), 0), "year"
    return None


def find_date_ranges(text: str) -> list[DateRange]:
    """Every ``start - end`` date range in ``text`` (``Jul 2022 - Present``, ``2019-2021``)."""
    lowered = re.sub(r"[\u2010-\u2015\u2212]", "-", text.lower())
    ranges: list[DateRange] = []
    for match in _RANGE.finditer(lowered):
        start = _pick(match, "s")
        if start is None:
            continue
        end = None if match.group("present") else _pick(match, "e")
        end_point = None if end is None else end[0]
        ranges.append(DateRange(start=start[0], end=end_point, style=start[1]))
    return ranges


def find_headings(text: str) -> set[str]:
    """Which of :data:`SECTION_ALIASES` appear as heading lines in ``text``."""
    found: set[str] = set()
    for raw in text.splitlines():
        line = fold(raw.strip().strip("#*:").strip())
        if not line or len(line.split()) > 4:
            continue
        for section, aliases in SECTION_ALIASES.items():
            if line in aliases:
                found.add(section)
    return found


def master_text(master: FactBank) -> str:
    """All fact text and skills of the bank, folded (what the member truly has)."""
    parts: list[str] = []
    for item in master.items:
        parts.append(item.text)
        parts.extend(item.skills)
    return fold("\n".join(parts))


@dataclass(slots=True)
class _Keyword:
    display: str
    weight: float
    required: bool
    alternatives: tuple[str, ...]


def _keywords(jd: JdExtraction) -> list[_Keyword]:
    by_canonical: dict[str, _Keyword] = {}
    groups: list[tuple[list[str], float, bool]] = [
        (jd.required_skills, 2.0, True),
        (jd.nice_to_have_skills, 1.0, False),
        (jd.keywords, 1.0, False),
    ]
    for names, weight, required in groups:
        for name in names:
            if not fold(name):
                continue
            canonical = canonical_skill(name)
            existing = by_canonical.get(canonical)
            if existing is None:
                by_canonical[canonical] = _Keyword(
                    display=name.strip(),
                    weight=weight,
                    required=required,
                    alternatives=skill_alternatives(name, jd.synonyms),
                )
            elif weight > existing.weight:
                existing.weight, existing.required = weight, required
    return list(by_canonical.values())


def _coverage(items: list[_Keyword], matched: set[str]) -> float | None:
    total = sum(k.weight for k in items)
    if total == 0:
        return None
    return 100.0 * sum(k.weight for k in items if k.display in matched) / total


def _title_score(resume_text: str, jd_title: str) -> float:
    core = [
        t
        for t in normalize_title(jd_title).split()
        if not t.isdigit() and t not in _LEVEL_WORDS and len(t) > 1
    ]
    if not core:
        return 100.0
    wanted = set(core)
    best = 0.0
    for line in resume_text.splitlines():
        tokens = set(normalize_title(line).split())
        if tokens:
            best = max(best, len(wanted & tokens) / len(wanted))
    return 100.0 * best


def _dates_score(resume_text: str, reference_year: int) -> float:
    ranges = find_date_ranges(resume_text)
    if not ranges:
        return 0.0
    score = 100.0 * sum(1 for r in ranges if r.is_valid(reference_year)) / len(ranges)
    if len({r.style for r in ranges}) > 1:
        score -= 10.0
    return max(score, 0.0)


class DeterministicAtsScorer:
    """Implements :class:`~snoozehire.contracts.resume.Scorer` (C4, BF18). No LLM.

    ``weights`` overrides :data:`DEFAULT_WEIGHTS` (unknown component names are refused).
    ``reference_year`` bounds plausible dates; pass it to make scores independent of the
    clock (it defaults to the current UTC year when the scorer is created).
    """

    def __init__(
        self, weights: Mapping[str, float] | None = None, *, reference_year: int | None = None
    ) -> None:
        self.reference_year = reference_year or datetime.now(UTC).year
        merged = dict(DEFAULT_WEIGHTS)
        for name, value in (weights or {}).items():
            if name not in DEFAULT_WEIGHTS:
                msg = f"unknown score component {name!r}; use {sorted(DEFAULT_WEIGHTS)}"
                raise ValueError(msg)
            if value < 0:
                msg = f"weight for {name!r} must be >= 0"
                raise ValueError(msg)
            merged[name] = float(value)
        total = sum(merged.values())
        if total <= 0:
            msg = "at least one weight must be positive"
            raise ValueError(msg)
        self.weights: dict[str, float] = {k: v / total for k, v in merged.items()}

    def score(self, resume_text: str, jd: JdExtraction, master: FactBank) -> ScoreReport:
        """Score ``resume_text`` against ``jd``; list truthful targets and genuine gaps."""
        text = fold(resume_text)
        keywords = _keywords(jd)
        matched = {k.display for k in keywords if contains_any(text, k.alternatives)}
        missing = [k for k in keywords if k.display not in matched]

        bank_text = master_text(master)
        bank_skills = master.skills()

        def in_master(k: _Keyword) -> bool:
            if canonical_skill(k.display) in {canonical_skill(s) for s in bank_skills}:
                return True
            return contains_any(bank_text, k.alternatives) is not None

        required = [k for k in keywords if k.required]
        skills_pool = required or [k for k in keywords if k.display in jd.nice_to_have_skills]
        components = {
            "keywords": _coverage(keywords, matched),
            "skills": _coverage(skills_pool, matched),
            "title": _title_score(resume_text, jd.title),
            "sections": 100.0 * len(find_headings(resume_text)) / len(SECTION_ALIASES),
            "dates": _dates_score(resume_text, self.reference_year),
        }
        resolved = {name: 100.0 if value is None else value for name, value in components.items()}
        total = sum(self.weights[name] * value for name, value in resolved.items())
        return ScoreReport(
            total=round(min(max(total, 0.0), 100.0), 1),
            components={k: round(v, 1) for k, v in resolved.items()},
            weights={k: round(v, 4) for k, v in self.weights.items()},
            matched_keywords=[k.display for k in keywords if k.display in matched],
            missing_keywords=[k.display for k in missing],
            missing_in_master=[k.display for k in missing if in_master(k)],
            genuine_gaps=[k.display for k in required if not in_master(k)],
            parse_ok=bool(resume_text.strip())
            and not any(g in resume_text for g in _LIGATURES)
            and "(cid:" not in resume_text,
            scorer_version=SCORER_VERSION,
        )
