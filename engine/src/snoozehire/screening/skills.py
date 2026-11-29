"""Tech vocabulary and the stack-match filter (BF15, A4).

The vocabulary (``data/skills.yaml``) maps synonyms to canonical skills ("k8s" ->
"kubernetes"). :meth:`SkillVocabulary.requirements` reads a JD and splits the skills
it names into required and nice-to-have, by section headings and inline phrases.
:func:`stack_match` weighs them against the member's fact bank: required skills count
1.0, nice-to-have 0.5, and the result is the matched share. Screening skips a job below
``screening.min_stack_match`` (default 50%).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from importlib import resources

import yaml
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "NICE_TO_HAVE_WEIGHT",
    "REQUIRED_WEIGHT",
    "SkillRequirements",
    "SkillVocabulary",
    "SkillVocabularyData",
    "StackMatch",
    "stack_match",
]

REQUIRED_WEIGHT = 1.0
NICE_TO_HAVE_WEIGHT = 0.5


class SkillVocabularyData(BaseModel):
    """The validated content of ``skills.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    skills: dict[str, list[str]]
    case_sensitive: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])


@dataclass(frozen=True, slots=True)
class SkillRequirements:
    """Skills a JD names, split by importance."""

    required: tuple[str, ...]
    nice_to_have: tuple[str, ...]

    @property
    def empty(self) -> bool:
        """True when the JD names no known skill."""
        return not self.required and not self.nice_to_have


_NICE_HEADING = re.compile(
    r"\b(?:nice to have|nice-to-have|good to have|preferred|bonus|desirable|plus points?|"
    r"would be a plus|is a plus|optional|extra credit|not required)\b",
    re.IGNORECASE,
)
_REQUIRED_HEADING = re.compile(
    r"\b(?:requirements|required|must have|must-have|qualifications|what you need|"
    r"what you bring|you have|about you|skills|responsibilities|what you will do|the role)\b",
    re.IGNORECASE,
)
_HEADING_MAX = 60


def _boundary_pattern(term: str) -> str:
    return rf"(?<![\w]){re.escape(term)}(?![\w])"


class SkillVocabulary:
    """Synonym -> canonical skill lookups and JD skill extraction (BF15)."""

    def __init__(self, data: SkillVocabularyData) -> None:
        self.data = data
        self._canonical: dict[str, str] = {}
        terms: dict[str, str] = {}
        for canonical, synonyms in data.skills.items():
            for term in (canonical, *synonyms):
                self._canonical.setdefault(term.lower(), canonical)
            # Only listed synonyms are searched for in text: a canonical name such as
            # "rest" is also an English word.
            for term in synonyms:
                terms.setdefault(term.lower(), canonical)
        self._terms = terms
        insensitive = sorted(terms, key=len, reverse=True)
        self._pattern = re.compile("|".join(_boundary_pattern(t) for t in insensitive))
        exact: dict[str, str] = {}
        for canonical, spellings in data.case_sensitive.items():
            for spelling in spellings:
                exact[spelling] = canonical
        self._exact = exact
        self._exact_pattern = (
            re.compile(
                "|".join(
                    rf"(?<![\w.+#-]){re.escape(s)}(?![\w+#-])"
                    for s in sorted(exact, key=len, reverse=True)
                )
            )
            if exact
            else None
        )

    @classmethod
    def default(cls) -> SkillVocabulary:
        """The shipped vocabulary, loaded once."""
        return _default_vocabulary()

    def canonical(self, name: str) -> str:
        """Canonical name of a skill ("Postgres" -> "postgresql"); unknown names are
        returned lower-cased and trimmed."""
        key = re.sub(r"\s+", " ", name.strip().lower())
        return self._canonical.get(key, key)

    def extract(self, text: str) -> list[str]:
        """Canonical skills mentioned in ``text``, in order of first mention."""
        found: list[tuple[int, str]] = []
        lowered = text.lower()
        for match in self._pattern.finditer(lowered):
            found.append((match.start(), self._terms[match.group(0)]))
        if self._exact_pattern is not None:
            for match in self._exact_pattern.finditer(text):
                found.append((match.start(), self._exact[match.group(0)]))
        found.sort()
        return list(dict.fromkeys(skill for _, skill in found))

    def requirements(self, text: str) -> SkillRequirements:
        """Split the skills a JD names into required and nice-to-have.

        A short heading line ("Nice to have:", "Requirements") switches the mode for the
        lines below it; a line that itself says "is a plus" or "preferred" counts as
        nice-to-have. Everything else is required.
        """
        required: list[str] = []
        nice: list[str] = []
        mode_nice = False
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            skills = self.extract(stripped)
            is_heading = len(stripped) <= _HEADING_MAX and not skills
            if is_heading and _NICE_HEADING.search(stripped):
                mode_nice = True
                continue
            if is_heading and _REQUIRED_HEADING.search(stripped):
                mode_nice = False
                continue
            line_nice = mode_nice or bool(_NICE_HEADING.search(stripped))
            (nice if line_nice else required).extend(skills)
        required_unique = list(dict.fromkeys(required))
        nice_unique = [s for s in dict.fromkeys(nice) if s not in set(required_unique)]
        return SkillRequirements(tuple(required_unique), tuple(nice_unique))


@cache
def _default_vocabulary() -> SkillVocabulary:
    text = resources.files("snoozehire.screening").joinpath("data/skills.yaml").read_text("utf-8")
    return SkillVocabulary(SkillVocabularyData.model_validate(yaml.safe_load(text)))


@dataclass(frozen=True, slots=True)
class StackMatch:
    """Weighted tech match of a JD against the member's skills (BF15)."""

    score: float | None
    matched: tuple[str, ...]
    missing: tuple[str, ...]
    required: tuple[str, ...]
    nice_to_have: tuple[str, ...]

    @property
    def detail(self) -> str:
        """Human-readable summary for the screening reason (PR-6)."""
        if self.score is None:
            return "no known skills in the JD"
        missing = f"; missing {', '.join(self.missing)}" if self.missing else ""
        return f"tech match {self.score:.0%} ({len(self.matched)} matched{missing})"


def stack_match(
    required: Sequence[str],
    nice_to_have: Sequence[str],
    member_skills: Iterable[str],
    vocabulary: SkillVocabulary | None = None,
) -> StackMatch:
    """Weighted share of the JD's skills the member has (BF15).

    Required skills weigh 1.0 and nice-to-have 0.5; a skill in both lists counts as
    required. Returns ``score`` None when the JD names no skills, so the rule cannot
    judge it.
    """
    vocab = vocabulary or SkillVocabulary.default()
    have = {vocab.canonical(s) for s in member_skills if s.strip()}
    req = list(dict.fromkeys(vocab.canonical(s) for s in required if s.strip()))
    nice = [
        s
        for s in dict.fromkeys(vocab.canonical(s) for s in nice_to_have if s.strip())
        if s not in req
    ]
    total = REQUIRED_WEIGHT * len(req) + NICE_TO_HAVE_WEIGHT * len(nice)
    if total == 0:
        return StackMatch(None, (), (), tuple(req), tuple(nice))
    matched = [s for s in (*req, *nice) if s in have]
    weight = sum(REQUIRED_WEIGHT for s in req if s in have) + sum(
        NICE_TO_HAVE_WEIGHT for s in nice if s in have
    )
    missing = [s for s in req if s not in have]
    return StackMatch(
        round(weight / total, 4), tuple(matched), tuple(missing), tuple(req), tuple(nice)
    )
