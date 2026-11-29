"""The Q&A bank: screening answers learnt once and reused (ON8, BF10, BF11).

* ``list``, ``stats``, ``export`` and ``import`` (JSON or CSV), per member.
* A new question is asked once (or parked) and then saved; **overwriting an existing
  answer needs an explicit flag** (BF10).
* Lookup is exact on the normalised key first, then fuzzy, but only between questions
  that differ in filler words: a fuzzy match never bridges a different country, number
  or negation ("authorised to work in the US" never answers "... in the UK"), so an
  unsure lookup returns None and the job is parked, never guessed (BF11).
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from pydantic import TypeAdapter
from rapidfuzz import fuzz

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.errors import SnoozeHireError
from snoozehire.contracts.resume import AnswerValue, QaEntry
from snoozehire.scoring.terms import content_tokens, fold

from .store import atomic_write, member_dir

__all__ = [
    "FileQaBankStore",
    "QaBank",
    "QaConflict",
    "QaImportReport",
    "QaStats",
    "question_key",
]

_FILLER = re.compile(
    r"^(?:please\s+|kindly\s+)?(?:(?:can|could|would)\s+you\s+(?:please\s+)?(?:tell\s+us\s+|share\s+|confirm\s+)?|"
    r"tell\s+us\s+|let\s+us\s+know\s+)?"
)
_CRITICAL = frozenset(
    {
        "not",
        "no",
        "never",
        "without",
        "us",
        "usa",
        "uk",
        "eu",
        "india",
        "canada",
        "germany",
        "france",
        "netherlands",
        "ireland",
        "australia",
        "singapore",
        "current",
        "expected",
        "previous",
        "minimum",
        "maximum",
        "monthly",
        "annual",
        "hourly",
    }
)
_ANSWER = TypeAdapter[AnswerValue](cast("type[AnswerValue]", AnswerValue))


class QaConflict(SnoozeHireError):
    """An answer for this question exists; pass ``overwrite=True`` to replace it (BF10)."""

    code = "qa_conflict"


def question_key(text: str) -> str:
    """Normalised lookup key: folded, punctuation removed, filler phrases dropped."""
    folded = fold(text)
    folded = re.sub(r"[^a-z0-9+# ]+", " ", folded)
    folded = re.sub(r"\s+", " ", folded).strip()
    folded = _FILLER.sub("", folded).strip()
    return folded[:200] or "question"


def _tokens(key: str) -> set[str]:
    return set(content_tokens(key))


def _compatible(a: str, b: str) -> bool:
    """Same content words, apart from at most one non-critical word."""
    left, right = _tokens(a), _tokens(b)
    diff = left ^ right
    if diff & _CRITICAL or any(t.isdigit() for t in diff):
        return False
    return len(diff) <= 1


@dataclass(frozen=True, slots=True)
class QaStats:
    """Summary of a member's Q&A bank (BF10)."""

    total: int
    by_country: dict[str, int]
    never_used: int
    most_used: list[tuple[str, int]]


@dataclass(frozen=True, slots=True)
class QaImportReport:
    """What an import did."""

    added: int
    overwritten: int
    skipped: list[str]


class QaBank:
    """One member's Q&A bank."""

    def __init__(self, member_id: str, entries: Iterable[QaEntry] = ()) -> None:
        self.member_id = member_id
        self._entries: dict[tuple[str, str | None], QaEntry] = {}
        for entry in entries:
            self._entries[(entry.key, entry.country)] = entry

    def __len__(self) -> int:
        return len(self._entries)

    def entries(self) -> list[QaEntry]:
        """Every entry, sorted by key then country."""
        return sorted(self._entries.values(), key=lambda e: (e.key, e.country or ""))

    def get(self, key: str, country: str | None = None) -> QaEntry | None:
        """The entry for ``key`` in ``country``, falling back to the country-less one."""
        return self._entries.get((key, country)) or self._entries.get((key, None))

    def find(
        self, question: str, *, country: str | None = None, threshold: float = 90.0
    ) -> QaEntry | None:
        """Exact key match, else a safe fuzzy match (see module docs), else None."""
        key = question_key(question)
        exact = self.get(key, country)
        if exact is not None:
            return exact
        scored = [
            (fuzz.token_set_ratio(key, entry.key), entry)
            for entry in self._entries.values()
            if entry.country in {None, country} and _compatible(key, entry.key)
        ]
        scored = [(score, entry) for score, entry in scored if score >= threshold]
        if not scored:
            return None
        top = max(score for score, _ in scored)
        leaders = [entry for score, entry in scored if score == top]
        if len({json.dumps(e.answer) for e in leaders}) > 1:
            return None  # two different answers fit equally well: ask instead
        return leaders[0]

    def add(
        self,
        question: str,
        answer: AnswerValue,
        *,
        country: str | None = None,
        overwrite: bool = False,
        key: str | None = None,
    ) -> QaEntry:
        """Save an answer. Raises :class:`QaConflict` if one exists, unless ``overwrite``."""
        normalised = key or question_key(question)
        existing = self._entries.get((normalised, country))
        if existing is not None and not overwrite:
            msg = f"an answer for {normalised!r} already exists; use overwrite to replace it"
            raise QaConflict(msg)
        now = utc_now()
        entry = QaEntry(
            key=normalised,
            question=question,
            answer=answer,
            country=country,
            times_used=existing.times_used if existing else 0,
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )
        self._entries[(normalised, country)] = entry
        return entry

    def remove(self, key: str, country: str | None = None) -> bool:
        """Delete one entry; True when it existed."""
        return self._entries.pop((key, country), None) is not None

    def record_use(self, entry: QaEntry) -> QaEntry:
        """Count one use of ``entry`` (for stats)."""
        updated = entry.model_copy(update={"times_used": entry.times_used + 1})
        self._entries[(entry.key, entry.country)] = updated
        return updated

    def stats(self, top: int = 10) -> QaStats:
        """Totals, per-country counts, unused entries and the most-used keys."""
        entries = self.entries()
        by_country = Counter(e.country or "any" for e in entries)
        ranked = sorted(entries, key=lambda e: (-e.times_used, e.key))
        return QaStats(
            total=len(entries),
            by_country=dict(sorted(by_country.items())),
            never_used=sum(1 for e in entries if e.times_used == 0),
            most_used=[(e.key, e.times_used) for e in ranked[:top] if e.times_used],
        )

    # ------------------------------------------------------------------ export / import

    def export_json(self) -> str:
        """All entries as a JSON list."""
        return json.dumps([e.model_dump(mode="json") for e in self.entries()], indent=2)

    def export_csv(self) -> str:
        """All entries as CSV (non-text answers are JSON-encoded)."""
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["key", "question", "answer", "country", "times_used"])
        for e in self.entries():
            answer = e.answer if isinstance(e.answer, str) else json.dumps(e.answer)
            writer.writerow([e.key, e.question, answer, e.country or "", e.times_used])
        return buffer.getvalue()

    def _import(self, rows: Iterable[QaEntry], overwrite: bool) -> QaImportReport:
        added = overwritten = 0
        skipped: list[str] = []
        for row in rows:
            slot = (row.key, row.country)
            if slot in self._entries:
                if not overwrite:
                    skipped.append(row.key)
                    continue
                overwritten += 1
            else:
                added += 1
            self._entries[slot] = row.model_copy(update={"updated_at": utc_now()})
        return QaImportReport(added=added, overwritten=overwritten, skipped=skipped)

    def import_json(self, text: str, *, overwrite: bool = False) -> QaImportReport:
        """Import entries exported by :meth:`export_json` (validated)."""
        raw = json.loads(text)
        if not isinstance(raw, list):
            msg = "a Q&A import must be a JSON list of entries"
            raise ValueError(msg)
        rows = [QaEntry.model_validate(item) for item in cast("list[object]", raw)]
        return self._import(rows, overwrite)

    def import_csv(self, text: str, *, overwrite: bool = False) -> QaImportReport:
        """Import entries from CSV with ``question`` and ``answer`` columns (``key``,
        ``country`` and ``times_used`` optional)."""
        rows: list[QaEntry] = []
        for record in csv.DictReader(io.StringIO(text)):
            question = (record.get("question") or "").strip()
            raw_answer = record.get("answer") or ""
            if not question:
                continue
            answer: AnswerValue = raw_answer
            if raw_answer[:1] in {"[", "t", "f"} or raw_answer.replace(".", "", 1).isdigit():
                try:
                    answer = _ANSWER.validate_json(raw_answer)
                except ValueError:
                    answer = raw_answer
            rows.append(
                QaEntry(
                    key=(record.get("key") or "").strip() or question_key(question),
                    question=question,
                    answer=answer,
                    country=(record.get("country") or "").strip().upper() or None,
                    times_used=int(record.get("times_used") or 0),
                )
            )
        return self._import(rows, overwrite)


class FileQaBankStore:
    """Keeps each member's Q&A bank in ``<root>/<member_id>/qa_bank.json``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, member_id: str) -> Path:
        return member_dir(self.root, member_id) / "qa_bank.json"

    def load(self, member_id: str) -> QaBank:
        """The member's bank (empty when none is saved yet)."""
        path = self._path(member_id)
        if not path.is_file():
            return QaBank(member_id)
        raw = cast("list[object]", json.loads(path.read_text("utf-8")))
        return QaBank(member_id, (QaEntry.model_validate(item) for item in raw))

    def save(self, bank: QaBank) -> None:
        """Write the member's bank atomically."""
        atomic_write(self._path(bank.member_id), bank.export_json())
