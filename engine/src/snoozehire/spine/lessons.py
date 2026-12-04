"""Site lessons: the engine learns how to operate a job site from its own runs (X6).

After every model-driven (tier-2) application, a small **tool-less** review step reads
how the run went (the masked step trace and why it stopped) and keeps at most
:data:`MAX_LESSONS` one-line lessons for that site ("on this site Next only works after
the Country code dropdown is chosen"). The next run on the same site gets them.

Runs that submit cleanly are reviewed too, so lessons also capture what worked: every
lesson kept after a clean submit counts as **confirmed** (:attr:`SiteLessons.confirmed`);
a lesson that review dropped was contradicted by the success and is gone. Confirmed
lessons rank first, and a run that parked cannot drop one (:func:`merge_lessons`): only a
later success can.
Applied automatically, unlike the X6 adapter proposals, because of what lessons can and
cannot do:

* **Hints, never rules.** A lesson reaches the next run as untrusted data (its own
  ``<untrusted_data>`` block, S3): it can say how a site behaves, never change the run's
  instructions, tools, pinned hosts, the honesty rules or the submit gate, all of which
  live in code.
* **Cleaned in code** (:func:`clean_lessons`): links, email addresses and code-like
  tokens are removed and text that reads like an instruction override is dropped, so a
  hostile page cannot plant a lesson that points elsewhere.
* **Versioned** (``<member>/lessons/<site>/v0001.json``, ...): every change is a new
  version, so :meth:`FileLessonStore.rollback` restores the previous one.

A site is the employer's own domain (``globex.example``), the ATS family for multi-tenant
portals (``workday``: what one Workday tenant teaches holds for all), or ``linkedin``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from pydantic import AwareDatetime, Field

from snoozehire.browser.evidence import TraceEntry, safe_segment
from snoozehire.browser.hosts import KNOWN_ATS_HOSTS, employer_domain, host_of
from snoozehire.contracts._base import ContractModel, MemberId, utc_now
from snoozehire.contracts.driver import ModelTier, StepKind, StepSpec
from snoozehire.contracts.jobs import PortalKind
from snoozehire.mail.otp import redact_codes
from snoozehire.profile.store import VersionedJsonStore

__all__ = [
    "LESSON_STEP",
    "MAX_LESSONS",
    "MAX_LESSON_CHARS",
    "FileLessonStore",
    "LessonReview",
    "SiteLessons",
    "clean_lessons",
    "lesson_site",
    "merge_lessons",
    "review_spec",
    "trace_lines",
]

LESSON_STEP = "site_lessons.v1"
MAX_LESSONS = 8
MAX_LESSON_CHARS = 280
_MAX_TRACE_LINES = 60

_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|forget|override)\b.{0,40}\b(?:instruction|rule|prompt|previous|above)"
    r"|\bsystem prompt\b|\bbypass\b|\bsolve the captcha\b|\bnew instructions?\b",
    re.IGNORECASE,
)

_INSTRUCTIONS = (
    "You keep a short list of lessons about operating one job-application website, for "
    "the next run of this engine on the same site. Read how the latest run went (its "
    "step trace and why it stopped) and the current lessons, then return the full new "
    "list: at most 8 lessons, each one plain sentence of at most 280 characters, about "
    "how the site behaves and what to do on it (which control to use, in what order, "
    "what blocks the Next button, which steps need the engine's fill_credential or "
    "fill_otp tools). Keep lessons that still hold, rewrite or drop ones the latest run "
    "proved wrong, and add what it newly showed. Never include personal data, answers "
    "to questions, codes, passwords, links or email addresses, and nothing about getting "
    "around CAPTCHAs, bot checks or the engine's own rules. If the run taught nothing "
    "new, return the current lessons unchanged. When the run submitted cleanly, its steps "
    "show what works on this site: keep the lessons it followed, drop any it proved wrong, "
    "and add what made it work. Lessons in confirmed_lessons held on an earlier clean "
    "submit; keep them unless this run clearly proved them wrong. Order the list most "
    "useful first."
)


class SiteLessons(ContractModel):
    """The lessons kept for one site (one version)."""

    site: str
    version: int = 0
    lessons: list[str] = Field(default_factory=list[str], max_length=MAX_LESSONS)
    confirmed: list[str] = Field(
        default_factory=list[str],
        max_length=MAX_LESSONS,
        description="The lessons that held on a run that submitted cleanly (a subset of "
        "``lessons``, listed first there).",
    )
    updated_at: AwareDatetime = Field(default_factory=utc_now)
    source_opportunity: str | None = None
    note: str = ""


class LessonReview(ContractModel):
    """Structured output of the review step."""

    lessons: list[str] = Field(default_factory=list[str], max_length=MAX_LESSONS)


def lesson_site(apply_url: str, portal: PortalKind) -> str | None:
    """The site a job's lessons belong to (see the module docstring); None without a host."""
    if portal is not PortalKind.UNKNOWN and portal in KNOWN_ATS_HOSTS:
        return portal.value
    host = host_of(apply_url)
    if not host:
        return None
    return employer_domain(host) or host


def clean_lessons(raw: Sequence[str]) -> list[str]:
    """Lessons as stored: one line each, links, emails and code-like tokens removed,
    instruction-like text dropped, at most :data:`MAX_LESSONS` distinct ones."""
    out: list[str] = []
    for item in raw:
        text = " ".join(str(item).split())
        text = _EMAIL.sub("", _URL.sub("", text))
        text = " ".join(redact_codes(text).split())
        if len(text) < 8 or _OVERRIDE.search(text):
            continue
        text = text[:MAX_LESSON_CHARS].rstrip()
        if text not in out:
            out.append(text)
        if len(out) == MAX_LESSONS:
            break
    return out


def merge_lessons(
    learned: Sequence[str], confirmed: Sequence[str], *, submitted: bool
) -> tuple[list[str], list[str]]:
    """``(lessons, confirmed)`` to keep after a review returned ``learned`` (already
    cleaned). After a clean submit everything the review kept is confirmed and what it
    dropped is gone (the success contradicted it). After any other run, confirmed
    lessons the review dropped come back: a park does not outweigh a success. Confirmed
    lessons come first; at most :data:`MAX_LESSONS` in all."""
    if submitted:
        kept = list(learned[:MAX_LESSONS])
        return kept, list(kept)
    held = [c for c in confirmed if c]
    rest = [item for item in learned if item not in held]
    kept = [*held, *rest][:MAX_LESSONS]
    return kept, [item for item in held if item in kept]


def trace_lines(trace: Sequence[TraceEntry]) -> list[str]:
    """A compact view of a masked trace for the review step: action, label, outcome.
    Typed values were never in the trace; links are removed here too."""
    lines: list[str] = []
    for entry in trace[-_MAX_TRACE_LINES:]:
        parts = [entry.action]
        label = entry.label or entry.selector
        if label:
            parts.append(repr(label[:80]))
        if entry.outcome and entry.outcome != "ok":
            parts.append(f"-> {entry.outcome}")
        if entry.detail:
            parts.append(f"({entry.detail[:120]})")
        lines.append(_URL.sub("", " ".join(parts)))
    return lines


def review_spec(
    *,
    member_id: MemberId,
    opportunity_id: str,
    site: str,
    outcome: str,
    stop_reason: str,
    trace: Sequence[str],
    current: Sequence[str],
    confirmed: Sequence[str] = (),
) -> StepSpec:
    """The tool-less, cheap-tier review step. Everything it reads came from pages or an
    earlier run, so all of it is untrusted data (S3)."""
    return StepSpec(
        kind=StepKind.GENERIC,
        name=LESSON_STEP,
        member_id=member_id,
        opportunity_id=opportunity_id,
        instructions=_INSTRUCTIONS,
        input={
            "site": site,
            "outcome": outcome,
            "stop_reason": stop_reason[:1500],
            "steps": list(trace),
            "current_lessons": list(current),
            "confirmed_lessons": [c for c in confirmed if c in current],
        },
        untrusted_keys=["stop_reason", "steps", "current_lessons", "confirmed_lessons"],
        tools=[],
        output_schema=StepSpec.schema_for(LessonReview),
        model_tier=ModelTier.CHEAP,
        max_turns=2,
        max_output_tokens=1_500,
        timeout_s=120.0,
    )


class FileLessonStore:
    """Versioned lessons per member and site, under ``<root>/<member>/lessons/<site>/``."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _store(self, site: str) -> VersionedJsonStore[SiteLessons]:
        slug = safe_segment(site, limit=80).lower()
        return VersionedJsonStore(self._root, f"lessons/{slug}", SiteLessons)

    async def latest(self, member_id: MemberId, site: str) -> SiteLessons | None:
        """The current lessons for ``site``, or None."""
        return await asyncio.to_thread(self._store(site).latest, member_id)

    async def save(
        self,
        member_id: MemberId,
        site: str,
        lessons: Sequence[str],
        *,
        source_opportunity: str | None = None,
        note: str = "",
        now: datetime | None = None,
        confirmed: Sequence[str] = (),
    ) -> SiteLessons:
        """Store ``lessons`` (cleaned) as the next version; ``confirmed`` keeps only the
        ones among them."""
        kept = clean_lessons(lessons)
        document = SiteLessons(
            site=site,
            lessons=kept,
            confirmed=[item for item in kept if item in set(confirmed)],
            updated_at=now or utc_now(),
            source_opportunity=source_opportunity,
            note=note[:200],
        )
        return await asyncio.to_thread(self._store(site).save_next, member_id, document)

    async def rollback(self, member_id: MemberId, site: str) -> SiteLessons | None:
        """Save the version before the current one again as the newest; None when there
        is no earlier version."""
        store = self._store(site)
        versions = await asyncio.to_thread(store.versions, member_id)
        if len(versions) < 2:
            return None
        previous = await asyncio.to_thread(store.load, member_id, versions[-2])
        if previous is None:
            return None
        return await self.save(
            member_id,
            site,
            previous.lessons,
            note=f"rolled back to version {previous.version}",
            confirmed=previous.confirmed,
        )
