"""Rule-based classification of LinkedIn DMs and action-item extraction (E4, E5, QA3).

Offer, interview and assessment favour recall: a message mentioning any of them is
flagged, since missing one is costlier than a false alarm (architecture failure table).
Only job-related messages become tracker events; personal chats are not stored (PV).
"""

from __future__ import annotations

import re
from datetime import date, datetime, time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from snoozehire.contracts.connectors import ActionItem, ActionItemKind, MessageClass

from .parser import parse_date_text

__all__ = [
    "ASSESSMENT_HOSTS",
    "JOB_CLASSES",
    "SCHEDULING_HOSTS",
    "classify_dm",
    "extract_action_items",
    "extract_deadline",
]

ASSESSMENT_HOSTS: dict[str, str] = {
    "hackerrank.com": "hackerrank",
    "codility.com": "codility",
    "codesignal.com": "codesignal",
    "hackerearth.com": "hackerearth",
    "testgorilla.com": "testgorilla",
    "coderbyte.com": "coderbyte",
    "leetcode.com": "leetcode",
    "karat.com": "karat",
    "mettl.com": "mettl",
}
"""Coding-assessment platforms (E5)."""

SCHEDULING_HOSTS: tuple[str, ...] = (
    "calendly.com",
    "cal.com",
    "goodtime.io",
    "doodle.com",
    "zcal.co",
)

JOB_CLASSES: frozenset[MessageClass] = frozenset(
    {
        MessageClass.OFFER,
        MessageClass.INTERVIEW,
        MessageClass.ASSESSMENT,
        MessageClass.REJECTION,
        MessageClass.RECRUITER_MESSAGE,
        MessageClass.ACTION_NEEDED,
    }
)
"""Classes that become tracker events and alerts."""

_URL = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)
_OFFER = re.compile(
    r"\boffer letter\b|\bpleased to offer\b|\bextend (?:you )?an offer\b|\bjob offer\b|"
    r"\bcompensation package\b|\boffer of employment\b",
    re.IGNORECASE,
)
_ASSESSMENT = re.compile(
    r"\bcoding (?:assessment|test|challenge|round)\b|\bonline assessment\b|\btake[- ]home\b|"
    r"\btechnical (?:assessment|test)\b|\bassignment\b",
    re.IGNORECASE,
)
_INTERVIEW = re.compile(
    r"\binterview\b|\bschedule (?:a |an )?(?:call|chat|time)\b|\bpick a (?:slot|time)\b|"
    r"\byour availability\b|\bavailable for a (?:call|chat)\b|\bphone screen\b|\bhop on a call\b",
    re.IGNORECASE,
)
_REJECTION = re.compile(
    r"\bunfortunately\b|\bnot moving forward\b|\bmove forward with other candidates\b|"
    r"\bposition (?:has been )?filled\b|\bregret to inform\b",
    re.IGNORECASE,
)
_ACTION = re.compile(
    r"\bconfirm (?:your )?identity\b|\bcomplete (?:your|the) application\b|\bverify your email\b",
    re.IGNORECASE,
)
_RECRUITER_HEADLINE = re.compile(
    r"\brecruit|\btalent\b|\bhiring\b|\bhr\b|\bpeople (?:team|partner)\b|\bsourcer\b|"
    r"\bengineering manager\b|\bhead of engineering\b|\bcto\b|\bfounder\b",
    re.IGNORECASE,
)
_JOB_WORDS = re.compile(
    r"\brole\b|\bposition\b|\bopportunit|\bopening\b|\bhiring\b|\bjob\b|\bteam\b|\bresume\b|\bcv\b",
    re.IGNORECASE,
)
_DEADLINE = re.compile(
    r"\b(?:by|before|due|until|deadline(?: is)?:?)\s+(?:end of\s+)?"
    r"((?:\w+day,?\s+)?(?:[a-z]{3,9}\.?\s+\d{1,2}(?:,?\s+\d{4})?|\d{1,2}\s+[a-z]{3,9}\.?(?:,?\s+\d{4})?|"
    r"\d{4}-\d{2}-\d{2}))",
    re.IGNORECASE,
)


def _host_matches(url: str, hosts: tuple[str, ...] | list[str]) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    return next((h for h in hosts if host == h or host.endswith(f".{h}")), None)


def classify_dm(
    text: str, *, headline: str = "", inmail: bool = False
) -> tuple[MessageClass, float]:
    """Classify one DM (or the new messages of a thread joined together)."""
    urls = _URL.findall(text)
    if _OFFER.search(text):
        return MessageClass.OFFER, 0.85
    if any(_host_matches(u, list(ASSESSMENT_HOSTS)) for u in urls) or _ASSESSMENT.search(text):
        return MessageClass.ASSESSMENT, 0.85
    if _REJECTION.search(text):
        return MessageClass.REJECTION, 0.8
    if any(_host_matches(u, SCHEDULING_HOSTS) for u in urls) or _INTERVIEW.search(text):
        return MessageClass.INTERVIEW, 0.8
    if _ACTION.search(text):
        return MessageClass.ACTION_NEEDED, 0.7
    if inmail or (_RECRUITER_HEADLINE.search(headline) and _JOB_WORDS.search(text)):
        return MessageClass.RECRUITER_MESSAGE, 0.7
    return MessageClass.OTHER, 0.5


def extract_deadline(text: str, *, now: datetime, tz: str = "UTC") -> datetime | None:
    """The first explicit deadline ("by December 4", "before 2026-12-05"), end of day."""
    match = _DEADLINE.search(text)
    if match is None:
        return None
    raw = re.sub(r"^\w+day,?\s+", "", match.group(1).strip(), flags=re.IGNORECASE)
    zone = ZoneInfo(tz)
    today = now.astimezone(zone).date()
    parsed: date | None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            parsed = date.fromisoformat(raw)
        except ValueError:
            parsed = None
    else:
        parsed = parse_date_text(raw, today, future=True)
    if parsed is None:
        return None
    return datetime.combine(parsed, time(23, 59), tzinfo=zone).astimezone(ZoneInfo("UTC"))


def extract_action_items(
    text: str,
    label: MessageClass,
    *,
    now: datetime,
    tz: str = "UTC",
    opportunity_id: str | None = None,
) -> list[ActionItem]:
    """Assessment links, scheduling links and other requests, with deadlines (E5)."""
    deadline = extract_deadline(text, now=now, tz=tz)
    items: list[ActionItem] = []
    for url in _URL.findall(text):
        clean = url.rstrip(".,;:!?)")
        platform_host = _host_matches(clean, list(ASSESSMENT_HOSTS))
        if platform_host is not None:
            items.append(
                ActionItem(
                    kind=ActionItemKind.CODING_ASSESSMENT,
                    title=f"Complete the {ASSESSMENT_HOSTS[platform_host]} assessment",
                    url=clean,
                    platform=ASSESSMENT_HOSTS[platform_host],
                    deadline=deadline,
                    opportunity_id=opportunity_id,
                )
            )
        elif _host_matches(clean, SCHEDULING_HOSTS) is not None:
            items.append(
                ActionItem(
                    kind=ActionItemKind.SCHEDULE_INTERVIEW,
                    title="Pick an interview slot",
                    url=clean,
                    deadline=deadline,
                    opportunity_id=opportunity_id,
                )
            )
    if not items and label is MessageClass.ASSESSMENT:
        items.append(
            ActionItem(
                kind=ActionItemKind.TAKE_HOME
                if re.search(r"take[- ]home", text, re.I)
                else ActionItemKind.CODING_ASSESSMENT,
                title="Complete the assessment",
                deadline=deadline,
                opportunity_id=opportunity_id,
            )
        )
    if not items and label is MessageClass.INTERVIEW:
        items.append(
            ActionItem(
                kind=ActionItemKind.SCHEDULE_INTERVIEW,
                title="Reply with your availability",
                deadline=deadline,
                opportunity_id=opportunity_id,
            )
        )
    if _ACTION.search(text):
        kind = (
            ActionItemKind.CONFIRM_IDENTITY
            if re.search(r"identity", text, re.I)
            else ActionItemKind.COMPLETE_APPLICATION
        )
        items.append(
            ActionItem(
                kind=kind,
                title="Respond to the request",
                deadline=deadline,
                opportunity_id=opportunity_id,
            )
        )
    return items
