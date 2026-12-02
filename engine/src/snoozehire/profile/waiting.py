"""Questions a site asked after the application went out, waiting for the member (ON8).

Naukri asks the recruiter's questions only after its Apply click has sent the
application. A question no saved answer covers is skipped there with the site's own
"Skip this question" (never answered with a guess, BF11) and kept here, so the member
answers it once in the console; the answer goes to the Q&A bank for the next job. The
list lives next to the Q&A bank: ``<root>/<member_id>/waiting_questions.json``.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol, cast, runtime_checkable

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.resume import ScreeningQuestion

from .qa_bank import question_key
from .store import atomic_write, member_dir

__all__ = ["NotesWaiting", "WaitingQuestion", "WaitingQuestions"]

_MAX = 200
"""Kept questions per member, newest first (older ones drop off)."""


@dataclass(frozen=True, slots=True)
class WaitingQuestion:
    """One question waiting for the member's answer."""

    question: str
    where: str
    """Where it was asked ("Globex: Backend Engineer on Naukri")."""
    seen_at: str
    """When it was last asked (ISO 8601, UTC)."""


@runtime_checkable
class NotesWaiting(Protocol):
    """An answer provider that can keep a skipped question for the member."""

    async def note_waiting(self, question: ScreeningQuestion, where: str) -> None:
        """Keep ``question`` for the member to answer once (no answer was given)."""
        ...


class WaitingQuestions:
    """Each member's waiting questions in ``<root>/<member_id>/waiting_questions.json``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, member_id: str) -> Path:
        return member_dir(self.root, member_id) / "waiting_questions.json"

    def load(self, member_id: str) -> list[WaitingQuestion]:
        """The member's waiting questions, newest first (empty when none)."""
        path = self._path(member_id)
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return []
        items: list[WaitingQuestion] = []
        for item in cast("list[object]", raw) if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            row = cast("dict[str, object]", item)
            question, where, seen = row.get("question"), row.get("where"), row.get("seen_at")
            if isinstance(question, str) and question.strip():
                items.append(
                    WaitingQuestion(
                        question=question,
                        where=where if isinstance(where, str) else "",
                        seen_at=seen if isinstance(seen, str) else "",
                    )
                )
        return items

    def add(self, member_id: str, question: str, where: str) -> None:
        """Keep ``question`` (asked at ``where``); a question already kept moves to the
        top instead of being kept twice."""
        text = " ".join(question.split())[:500]
        if not text:
            return
        key = question_key(text)
        kept = [w for w in self.load(member_id) if question_key(w.question) != key]
        entry = WaitingQuestion(text, where[:200], utc_now().isoformat())
        self._save(member_id, [entry, *kept][:_MAX])

    def remove(self, member_id: str, question: str) -> bool:
        """Drop ``question`` (answered); True when it was kept."""
        key = question_key(question)
        kept = self.load(member_id)
        left = [w for w in kept if question_key(w.question) != key]
        if len(left) == len(kept):
            return False
        self._save(member_id, left)
        return True

    def _save(self, member_id: str, items: list[WaitingQuestion]) -> None:
        atomic_write(self._path(member_id), json.dumps([asdict(w) for w in items], indent=2))
