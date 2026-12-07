"""Dead postings close themselves: a page that says the job is gone ends the job.

An apply run that lands on "this job has expired", "the position has been filled", a
404 or "page not found" used to park the job (as ``other`` or ``low_confidence``), and
it sat in the member's queue although nothing was left to do. The engine now closes it
(``screened_closed``, the state BF1 uses for a closed posting) with an audit note.

Conservative on purpose: a phrase counts only when it is about the job or the page
(a job noun next to "expired", "filled", "no longer ..."), so form text such as
"expired documents are not accepted" or "this option is no longer available" never
closes a job. A 404 counts only in what a run saw on the page (a park's detail) and
only next to "error", "HTTP", "status" or "not found": an error message (a failed run,
the BF9 "last error") may carry a 404 from an API or upload endpoint, not the posting.
BF1 already closes a posting whose own URL answers 404. An apply link that leads to a
different job ("that is a different role") closes the same way, with its own note:
there is nothing to apply to through it.
"""

from __future__ import annotations

import re

from snoozehire.adapters.base import MODEL_REPORT_LABEL, QUESTION_SEPARATOR
from snoozehire.contracts.jobs import ParkReason

__all__ = ["CLOSABLE_PARKS", "closing_note", "dead_posting_phrase"]

CLOSABLE_PARKS = frozenset(
    {
        ParkReason.OTHER,
        ParkReason.LOW_CONFIDENCE,
        ParkReason.STUCK,
        ParkReason.SELECTOR_BROKEN,
        ParkReason.ADAPTER_FAILED,
        ParkReason.UNKNOWN_PORTAL,
    }
)
"""Parks whose detail may say the posting is gone. Never a question (``needs_answer``),
a check, a sign-in or an unconfirmed submit: those wait for the member."""

_JOB = r"(?:job|position|posting|role|vacancy|opening|requisition|listing|advert(?:isement)?)"

_NOT_ABOUT_THE_JOB = (
    r"(?:session|link|token|code|password|document|certificat|passport|visa|licen|card"
    r"|offer|field|form|section|input|box|option|slot)"
)


def _gap(chars: int) -> str:
    """Up to ``chars`` characters within one sentence that never name something else
    that can expire (a session, a link, a document...)."""
    return rf"(?:(?!{_NOT_ABOUT_THE_JOB})[^.;?\n]){{0,{chars}}}?"


_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # "this job has expired", "the posting is expired", "job posting expired"
        rf"\b{_JOB}s?\b{_gap(40)}\b(?:has|have|is|was|had)\s+(?:now\s+|already\s+)?expired\b",
        rf"\b{_JOB}\s+expired\b",
        # "the job you are looking for no longer exists", "this position is no longer available"
        rf"\b{_JOB}s?\b{_gap(60)}\bno\s+longer\s+(?:exists?|available|active|open|online"
        r"|accepting\s+applications|listed|posted)\b",
        r"\bno\s+longer\s+accepting\s+applications\b",
        # "the position has been filled", "this role was filled"
        rf"\b{_JOB}s?\b{_gap(40)}\b(?:has\s+been|have\s+been|was|is\s+now|is\s+already)\s+filled\b",
        # "this job has been closed / removed"
        rf"\b{_JOB}s?\b{_gap(40)}\bhas\s+been\s+(?:closed|removed|taken\s+down|deleted)\b",
        rf"\b{_JOB}\s+(?:is|has)\s+(?:now\s+)?closed\b",
        # Seen live (model reports): "The posting appears to have been removed", "the
        # job posting may have been removed or closed".
        rf"\b{_JOB}s?\b{_gap(40)}\b(?:appears|seems|may|might|likely)\s+(?:to\s+)?(?:have\s+)?been\s+"
        r"(?:removed|closed|taken\s+down|deleted|filled)\b",
        # "The page you are looking for no longer exists"
        rf"\bpage\b{_gap(40)}\bno\s+longer\s+exists?\b",
        # "page not found", "job not found"
        r"\bpage\s+(?:was\s+)?not\s+found\b",
        r"\b(?:job|posting|position|vacancy|requisition)\s+(?:was\s+)?not\s+found\b",
        r"\b(?:job|posting|position|vacancy|requisition)\s+could\s+not\s+be\s+found\b",
    )
)

_STATUS_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(?:http|error|status(?:\s+code)?)\s*[:#]?\s*404\b",
        r"\b404\s*[-:\u2013\u2014]?\s*(?:not\s+found|error|page)\b",
        # "The apply URL returns a 404", "returns a \"Not found\" page"
        r"\b(?:returns?|returned|shows?|showed|loads?|loaded)\s+(?:an?\s+)?(?:http\s+)?404\b",
        r"\bnot\s+found\W{0,3}\s+page\b",
    )
)
"""A 404, only as an error: trusted in a park's page report only."""

_WRONG_JOB = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # Seen live (model report): 'The Apply link ... led to Workday requisition
        # R0435301, "GCP Data - AI Engineer, AS" in Pune. That is a different role from
        # the one the member chose'. Nothing to apply to: the posting's link is wrong.
        rf"\b(?:that|this|it)\s+is\s+(?:a\s+|an\s+)?(?:different|another|unrelated)\s+{_JOB}\b",
        rf"\b(?:apply|application)\s+(?:link|button|url)\b{_gap(120)}\b(?:led|leads|redirect\w*"
        rf"|went|goes|points?)\s+to\s+(?:a\s+|an\s+|the\s+)?(?:different|another|unrelated"
        rf"|wrong)\s+{_JOB}\b",
    )
)
"""The apply link leads to another job than the one chosen: closed like a dead posting,
with its own note. Read in a run's report only (never form text, which may ask about
"a different role")."""

_BF9_PARK = "retried "
"""Prefix of the BF9 park detail ("retried n times; last error: ..."): an error message."""


def dead_posting_phrase(text: str, *, page_report: bool = True) -> str | None:
    """The phrase in ``text`` that says the posting is gone, or None. The label a model's
    report carries (S3) is ignored. ``page_report=False`` (an error message) never
    counts a 404; neither does a BF9 park's "last error"."""
    body = text.removeprefix(MODEL_REPORT_LABEL)
    status = page_report and not body.startswith(_BF9_PARK)
    for pattern in (*_PATTERNS, *_STATUS_PATTERNS) if status else _PATTERNS:
        match = pattern.search(body)
        if match:
            return match.group(0)
    if text.startswith(MODEL_REPORT_LABEL):
        # Only the run's own report, never a question it asks (form text).
        report = body.split(QUESTION_SEPARATOR, 1)[0]
        for pattern in _WRONG_JOB:
            match = pattern.search(report)
            if match:
                return match.group(0)
    return None


def closing_note(text: str, phrase: str) -> str:
    """The lifecycle note for closing on ``phrase`` found in ``text``: a model's report
    stays labelled as unverified (S3), never shown as the engine's own finding."""
    what = (
        "the apply link leads to a different job"
        if any(p.fullmatch(phrase) for p in _WRONG_JOB)
        else "dead posting"
    )
    if text.startswith(MODEL_REPORT_LABEL):
        return f"{what}: the apply run reported (unverified): {phrase}"[:500]
    return f"{what}, closed by the engine: {phrase}"[:500]
