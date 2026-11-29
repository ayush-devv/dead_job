"""Action items with deadlines pulled from job mail (E5).

Deterministic extraction: coding-assessment links (HackerRank, Codility, CodeSignal,
HackerEarth and others), take-home assignments, interview scheduling links, "confirm
your identity" and "complete your application", each with a deadline when the mail
states one ("within 72 hours", "by Friday", "before 5 December 2026", "2026-12-05").
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from urllib.parse import urlsplit

from snoozehire.contracts.connectors import ActionItem, ActionItemKind, MailMessage, MessageClass

from .parse import domain_matches, html_to_text

__all__ = [
    "ASSESSMENT_PLATFORMS",
    "SCHEDULING_DOMAINS",
    "extract_action_items",
    "find_links",
    "parse_deadline",
]

ASSESSMENT_PLATFORMS: dict[str, str] = {
    "hackerrank.com": "hackerrank",
    "codility.com": "codility",
    "codesignal.com": "codesignal",
    "hackerearth.com": "hackerearth",
    "mettl.com": "mettl",
    "testgorilla.com": "testgorilla",
    "coderbyte.com": "coderbyte",
    "codingame.com": "codingame",
    "imocha.io": "imocha",
    "karat.com": "karat",
    "karat.io": "karat",
    "hirevue.com": "hirevue",
    "leetcode.com": "leetcode",
}
"""Assessment platform domains -> platform name."""

SCHEDULING_DOMAINS: tuple[str, ...] = (
    "calendly.com",
    "goodtime.io",
    "cal.com",
    "meetings.hubspot.com",
    "zcal.co",
    "savvycal.com",
    "youcanbook.me",
    "doodle.com",
    "calendar.app.google",
)
"""Interview scheduling link domains."""

_LINK = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_HREF = re.compile(r"""href\s*=\s*["'](https?://[^"']+)["']""", re.IGNORECASE)
_TAKE_HOME = re.compile(
    r"take[- ]?home|home assignment|coding assignment|assignment (attached|below)", re.IGNORECASE
)
_AVAILABILITY = re.compile(
    r"share your availability|let us know (your|a) (availability|time)|book a (time|slot)|"
    r"schedule (an|your|a|the) (interview|call)|pick a (time|slot)",
    re.IGNORECASE,
)
_IDENTITY = re.compile(r"(confirm|verify) your identity", re.IGNORECASE)
_COMPLETE = re.compile(
    r"complete your application|incomplete application|finish your application|"
    r"complete (the|your) (questionnaire|profile)",
    re.IGNORECASE,
)

_MONTHS = {
    name: i
    for i, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "ten": 10, "fourteen": 14, "a": 1, "an": 1,
}  # fmt: skip
_MONTH_RX = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DEADLINE_CUE = re.compile(
    r"\b(by|before|until|deadline|due|expires?|expiring|within|no later than|valid (?:until|for)|"
    r"complete (?:it|this|the \w+) (?:by|within)|in the next)\b",
    re.IGNORECASE,
)
_RELATIVE = re.compile(
    r"^\W*(?:in\s+)?(?:the next\s+)?(\d{1,3}|one|two|three|four|five|six|seven|ten|fourteen|an?)\s+"
    r"(business days?|working days?|days?|hours?|hrs?|weeks?)\b",
    re.IGNORECASE,
)
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DAY_MONTH = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+({_MONTH_RX})\.?,?(?:\s+(\d{{4}}))?\b",
    re.IGNORECASE,
)
_MONTH_DAY = re.compile(
    rf"\b({_MONTH_RX})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?(?:\s+(\d{{4}}))?\b", re.IGNORECASE
)
_WEEKDAY = re.compile(r"^\W*(?:this\s+|next\s+)?(" + "|".join(_WEEKDAYS) + r")\b", re.IGNORECASE)
_CUE_WINDOW = 80


def find_links(message: MailMessage) -> list[str]:
    """Every http(s) link in the HTML hrefs and the text, in order, deduplicated."""
    found: list[str] = []
    if message.html:
        found.extend(_HREF.findall(message.html))
    found.extend(_LINK.findall(message.text))
    return list(dict.fromkeys(link.rstrip(".,;") for link in found))


def _host(link: str) -> str:
    try:
        return (urlsplit(link).hostname or "").lower()
    except ValueError:
        return ""


def _relative(match: re.Match[str], received: datetime) -> datetime:
    raw, unit = match.group(1).lower(), match.group(2).lower()
    amount = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
    if unit.startswith(("hour", "hr")):
        return received + timedelta(hours=amount)
    if unit.startswith("week"):
        return received + timedelta(weeks=amount)
    if unit.startswith(("business", "working")):
        day, left = received, amount
        while left:
            day += timedelta(days=1)
            left -= day.weekday() < 5
        return day
    return received + timedelta(days=amount)


def _end_of(day: date, zone: tzinfo) -> datetime:
    return datetime.combine(day, time(23, 59), tzinfo=zone)


def _absolute(text: str, received: datetime, zone: tzinfo) -> datetime | None:
    local = received.astimezone(zone).date()
    candidates: list[date] = []
    for m in _ISO.finditer(text):
        candidates.append(_safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
    for m in _DAY_MONTH.finditer(text):
        candidates.append(
            _with_year(int(m.group(1)), _MONTHS[m.group(2).lower()], m.group(3), local)
        )
    for m in _MONTH_DAY.finditer(text):
        candidates.append(
            _with_year(int(m.group(2)), _MONTHS[m.group(1).lower()], m.group(3), local)
        )
    valid = [d for d in candidates if d != date.min and d >= local]
    return _end_of(min(valid), zone) if valid else None


def _safe_date(year: int, month: int, day: int) -> date:
    try:
        return date(year, month, day)
    except ValueError:
        return date.min


def _with_year(day: int, month: int, year: str | None, today: date) -> date:
    if year:
        return _safe_date(int(year), month, day)
    guess = _safe_date(today.year, month, day)
    if guess != date.min and guess < today - timedelta(days=1):
        guess = _safe_date(today.year + 1, month, day)
    return guess


def _weekday(match: re.Match[str], received: datetime, zone: tzinfo) -> datetime:
    local = received.astimezone(zone).date()
    target = _WEEKDAYS.index(match.group(1).lower())
    ahead = (target - local.weekday()) % 7 or 7
    return _end_of(local + timedelta(days=ahead), zone)


def parse_deadline(text: str, received_at: datetime, zone: tzinfo | None = None) -> datetime | None:
    """The earliest deadline stated after a cue word ("by", "within", "expires", ...),
    or None. Dates without a time mean the end of that day in ``zone`` (default: the
    received time's zone)."""
    tz: tzinfo = zone or received_at.tzinfo or UTC
    found: list[datetime] = []
    for cue in _DEADLINE_CUE.finditer(text):
        window = text[cue.end() : cue.end() + _CUE_WINDOW]
        relative = _RELATIVE.search(window)
        if relative is not None:
            found.append(_relative(relative, received_at))
            continue
        weekday = _WEEKDAY.search(window)
        if weekday is not None:
            found.append(_weekday(weekday, received_at, tz))
            continue
        absolute = _absolute(window, received_at, tz)
        if absolute is not None:
            found.append(absolute)
    return min(found) if found else None


def _platform(host: str) -> str | None:
    for domain, name in ASSESSMENT_PLATFORMS.items():
        if domain_matches(host, domain):
            return name
    return None


def _assessment_items(links: Iterable[str]) -> list[ActionItem]:
    items: dict[str, ActionItem] = {}
    for link in links:
        platform = _platform(_host(link))
        if platform is not None and platform not in items:
            items[platform] = ActionItem(
                kind=ActionItemKind.CODING_ASSESSMENT,
                title=f"{platform.capitalize()} assessment",
                url=link,
                platform=platform,
            )
    return list(items.values())


def _scheduling_link(links: Iterable[str]) -> str | None:
    for link in links:
        if any(domain_matches(_host(link), d) for d in SCHEDULING_DOMAINS):
            return link
    return None


def extract_action_items(
    message: MailMessage, classification: MessageClass, *, zone: tzinfo | None = None
) -> list[ActionItem]:
    """Action items in ``message`` (E5). Links are untrusted and stored for the member;
    the engine never opens them (S3)."""
    text = message.text or (html_to_text(message.html) if message.html else "")
    body = f"{message.subject}\n{text}"
    links = find_links(message)
    items = _assessment_items(links)
    if classification is MessageClass.ASSESSMENT and not items and _TAKE_HOME.search(body):
        items.append(ActionItem(kind=ActionItemKind.TAKE_HOME, title="Take-home assignment"))
    schedule = _scheduling_link(links)
    if schedule is not None or (
        classification is MessageClass.INTERVIEW and _AVAILABILITY.search(body)
    ):
        items.append(
            ActionItem(
                kind=ActionItemKind.SCHEDULE_INTERVIEW, title="Schedule the interview", url=schedule
            )
        )
    if _IDENTITY.search(body):
        items.append(
            ActionItem(kind=ActionItemKind.CONFIRM_IDENTITY, title="Confirm your identity")
        )
    if _COMPLETE.search(body):
        items.append(
            ActionItem(kind=ActionItemKind.COMPLETE_APPLICATION, title="Complete your application")
        )
    if not items:
        return []
    deadline = parse_deadline(body, message.received_at, zone)
    return [item.model_copy(update={"deadline": deadline}) for item in items]
