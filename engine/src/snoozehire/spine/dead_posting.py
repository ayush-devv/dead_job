"""Dead postings close themselves: a page that says the job is gone ends the job.

An apply run that lands on "this job has expired", "the position has been filled", a
404 or "page not found" used to park the job (as ``other`` or ``low_confidence``), and
it sat in the member's queue although nothing was left to do. The engine now closes it
(``screened_closed``, the state BF1 uses for a closed posting) with an audit note.

Conservative on purpose: a phrase counts only when it is about the job or the page
(a job noun next to "expired", "filled", "no longer ..."), so form text such as
"expired documents are not accepted" or "this option is no longer available" never
closes a job. A 404 counts only next to "error", "HTTP", "status" or "not found".
"""

from __future__ import annotations

import re

from snoozehire.adapters.base import MODEL_REPORT_LABEL
from snoozehire.contracts.jobs import ParkReason

__all__ = ["CLOSABLE_PARKS", "dead_posting_phrase"]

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
        # "page not found", "job not found"
        r"\bpage\s+(?:was\s+)?not\s+found\b",
        r"\b(?:job|posting|position|vacancy|requisition)\s+(?:was\s+)?not\s+found\b",
        r"\b(?:job|posting|position|vacancy|requisition)\s+could\s+not\s+be\s+found\b",
        # 404, only as an error
        r"\b(?:http|error|status(?:\s+code)?)\s*[:#]?\s*404\b",
        r"\b404\s*[-:\u2013\u2014]?\s*(?:not\s+found|error|page)\b",
    )
)


def dead_posting_phrase(text: str) -> str | None:
    """The phrase in ``text`` that says the posting is gone, or None. The label a model's
    report carries (S3) is ignored."""
    body = text.removeprefix(MODEL_REPORT_LABEL)
    for pattern in _PATTERNS:
        match = pattern.search(body)
        if match:
            return match.group(0)
    return None
