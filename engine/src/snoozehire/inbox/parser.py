"""Deterministic extraction from LinkedIn messaging pages and notification emails (E4, X4).

No model reads these pages: the conversation list, each thread and LinkedIn's
notification emails are parsed with selectors and rules only. All text is untrusted
(S3); it is stored and classified, never followed.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag
from pydantic import AwareDatetime, Field

from snoozehire.contracts._base import ContractModel
from snoozehire.contracts.connectors import MailMessage

__all__ = [
    "ConversationSummary",
    "LinkedInThread",
    "NotificationSignal",
    "ThreadMessage",
    "parse_conversation_list",
    "parse_date_text",
    "parse_linkedin_time",
    "parse_notification_email",
    "parse_thread",
    "thread_id_from_url",
]

_THREAD = re.compile(r"/messaging/thread/([^/?#]+)")
_MONTHS = {
    m: i
    for i, names in enumerate(
        [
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
        ],
        start=1,
    )
    for m in names
}
_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})\s*([ap]\.?m\.?)?", re.IGNORECASE)
_MONTH_DAY = re.compile(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?\b", re.IGNORECASE)
_DAY_MONTH = re.compile(r"\b(\d{1,2})\s+([a-z]{3,9})\.?(?:,?\s+(\d{4}))?\b", re.IGNORECASE)


class ConversationSummary(ContractModel):
    """One row of the conversation list."""

    thread_id: str = Field(min_length=1, max_length=256)
    url: str
    participant: str = ""
    snippet: str = ""
    time_text: str = ""
    unread: bool = False
    inmail: bool = False
    sponsored: bool = False


class ThreadMessage(ContractModel):
    """One message in a thread. ``text`` is untrusted."""

    sender: str
    text: str
    time_text: str = ""
    sent_at: AwareDatetime | None = None
    from_member: bool = False


class LinkedInThread(ContractModel):
    """One conversation as read from its page."""

    thread_id: str
    url: str
    participant: str = ""
    headline: str = ""
    messages: list[ThreadMessage] = Field(default_factory=list[ThreadMessage])

    @property
    def latest_incoming(self) -> ThreadMessage | None:
        """The newest message not written by the member, if it is the newest overall."""
        if not self.messages or self.messages[-1].from_member:
            return None
        return self.messages[-1]

    def incoming_since_member(self) -> list[ThreadMessage]:
        """Messages from the other side after the member's last message."""
        out: list[ThreadMessage] = []
        for message in reversed(self.messages):
            if message.from_member:
                break
            out.append(message)
        return list(reversed(out))


class NotificationSignal(ContractModel):
    """A LinkedIn "new message" notification email (E4 extra signal)."""

    participant: str = ""
    snippet: str = ""
    inmail: bool = False
    thread_url: str | None = None
    received_at: AwareDatetime
    message_id: str


def _clean(node: Tag | None) -> str:
    if node is None:
        return ""
    for hidden in node.select(".visually-hidden, .a11y-text"):
        hidden.decompose()
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def thread_id_from_url(url: str) -> str | None:
    """The thread ID in a ``/messaging/thread/<id>/`` URL."""
    match = _THREAD.search(urlsplit(url).path)
    return match.group(1) if match else None


def parse_linkedin_time(
    text: str, *, now: datetime, tz: str = "UTC", day: date | None = None
) -> datetime | None:
    """Turn ``"10:42 AM"``, ``"Yesterday"``, ``"Mon"``, ``"Nov 28"`` into an aware time.

    ``day`` is the date heading the message sits under, when known. Times are read in
    the member's time zone and returned in UTC.
    """
    zone = ZoneInfo(tz)
    local_now = now.astimezone(zone)
    lowered = text.strip().lower()
    base = day
    if base is None:
        if not lowered or lowered.startswith("today") or _CLOCK.fullmatch(lowered.strip()):
            base = local_now.date()
        elif lowered.startswith("yesterday"):
            base = local_now.date() - timedelta(days=1)
        elif (first := lowered.split()[0].rstrip(".,"))[:3] in _WEEKDAYS and first not in _MONTHS:
            back = (local_now.weekday() - _WEEKDAYS[first[:3]]) % 7 or 7
            base = local_now.date() - timedelta(days=back)
        else:
            base = _parse_date(lowered, local_now.date())
    if base is None:
        return None
    clock = _CLOCK.search(lowered)
    at = time(12, 0)
    if clock:
        hour, minute = int(clock.group(1)), int(clock.group(2))
        meridiem = (clock.group(3) or "").replace(".", "").lower()
        if meridiem == "pm" and hour < 12:
            hour += 12
        if meridiem == "am" and hour == 12:
            hour = 0
        at = time(hour % 24, minute)
    return datetime.combine(base, at, tzinfo=zone).astimezone(ZoneInfo("UTC"))


def _parse_date(text: str, today: date, *, future: bool = False) -> date | None:
    """Parse "Nov 28" / "28 November 2026". Without a year, past dates are assumed
    (message stamps) unless ``future`` (deadlines)."""
    for pattern, month_group, day_group in ((_MONTH_DAY, 1, 2), (_DAY_MONTH, 2, 1)):
        match = pattern.search(text)
        if match is None:
            continue
        month = _MONTHS.get(match.group(month_group).lower())
        if month is None:
            continue
        year = int(match.group(3)) if match.group(3) else today.year
        try:
            parsed = date(year, month, int(match.group(day_group)))
        except ValueError:
            return None
        if not match.group(3):
            if future and parsed < today:
                parsed = parsed.replace(year=year + 1)
            elif not future and parsed > today + timedelta(days=1):
                parsed = parsed.replace(year=year - 1)
        return parsed
    return None


def parse_date_text(text: str, today: date, *, future: bool = False) -> date | None:
    """Public wrapper of the date parser (deadlines use ``future=True``)."""
    return _parse_date(text.lower(), today, future=future)


def parse_conversation_list(
    html: str, *, base_url: str = "https://www.linkedin.com/"
) -> list[ConversationSummary]:
    """Parse the conversation list of the messaging page, in page order."""
    soup = BeautifulSoup(html, "lxml")
    rows: list[ConversationSummary] = []
    seen: set[str] = set()
    for item in soup.select(
        "li.msg-conversation-listitem, li.msg-conversations-container__convo-item"
    ):
        anchor = item.select_one("a[href*='/messaging/thread/']")
        href = anchor.get("href") if anchor is not None else None
        if not isinstance(href, str):
            continue
        url = urljoin(base_url, href)
        thread_id = thread_id_from_url(url)
        if thread_id is None or thread_id in seen:
            continue
        seen.add(thread_id)
        pills = " ".join(_clean(p).lower() for p in item.select(".msg-conversation-card__pill"))
        unread_node = item.select_one(
            ".notification-badge__count, .msg-conversation-card__unread-count"
        )
        rows.append(
            ConversationSummary(
                thread_id=thread_id,
                url=url,
                participant=_clean(
                    item.select_one(".msg-conversation-listitem__participant-names")
                ),
                snippet=_clean(item.select_one(".msg-conversation-card__message-snippet")),
                time_text=_clean(item.select_one("time")),
                unread=unread_node is not None and bool(_clean(unread_node)),
                inmail="inmail" in pills,
                sponsored="sponsored" in pills,
            )
        )
    return rows


def parse_thread(
    html: str,
    *,
    url: str,
    member_name: str,
    now: datetime,
    tz: str = "UTC",
) -> LinkedInThread:
    """Parse one conversation page. ``member_name`` marks the member's own messages."""
    soup = BeautifulSoup(html, "lxml")
    thread_id = thread_id_from_url(url) or url
    participant = _clean(soup.select_one(".msg-entity-lockup__entity-title"))
    headline = _clean(soup.select_one(".msg-entity-lockup__entity-info"))
    me = member_name.strip().lower()
    messages: list[ThreadMessage] = []
    local_today = now.astimezone(ZoneInfo(tz)).date()
    for event in soup.select("li.msg-s-message-list__event"):
        heading = _clean(event.select_one(".msg-s-message-list__time-heading")).lower()
        day: date | None = None
        if heading:
            if heading.startswith("today"):
                day = local_today
            elif heading.startswith("yesterday"):
                day = local_today - timedelta(days=1)
            else:
                day = _parse_date(heading, local_today)
        sender = ""
        for item in event.select(".msg-s-event-listitem"):
            name = _clean(item.select_one(".msg-s-message-group__name")) or sender
            sender = name
            body = _clean(item.select_one(".msg-s-event-listitem__body"))
            if not body:
                continue
            stamp = _clean(item.select_one(".msg-s-message-group__timestamp"))
            messages.append(
                ThreadMessage(
                    sender=name,
                    text=body,
                    time_text=stamp,
                    sent_at=parse_linkedin_time(stamp, now=now, tz=tz, day=day),
                    from_member=bool(me) and name.strip().lower() == me,
                )
            )
    return LinkedInThread(
        thread_id=thread_id, url=url, participant=participant, headline=headline, messages=messages
    )


_NOTIFY_SENDERS = re.compile(
    r"^(?:messages-noreply|inmail-hit-reply|messaging-digest-noreply|hit-reply)@linkedin\.com$",
    re.IGNORECASE,
)
_NOTIFY_SUBJECT = re.compile(
    r"^(?P<who>.+?) (?:sent you a (?:new )?message|just messaged you|messaged you|sent you an inmail)|"
    r"^new message from (?P<who2>.+)$|^inmail:\s*(?P<topic>.+)$|you have (?:a )?new messages?",
    re.IGNORECASE,
)


def parse_notification_email(message: MailMessage) -> NotificationSignal | None:
    """Recognise a LinkedIn new-message notification (do not drop it as noise, E4)."""
    if not _NOTIFY_SENDERS.match(message.from_address.strip()):
        return None
    match = _NOTIFY_SUBJECT.search(message.subject.strip())
    if match is None:
        return None
    who = (match.group("who") or match.group("who2") or "").strip()
    inmail = "inmail" in message.subject.lower() or "inmail" in message.from_address.lower()
    body = f"{message.text}\n{message.html or ''}"
    link = re.search(r"https://www\.linkedin\.com/messaging/thread/[^\s\"'<>]+", body)
    return NotificationSignal(
        participant=who,
        snippet=re.sub(r"\s+", " ", message.text).strip()[:300],
        inmail=inmail,
        thread_url=link.group(0) if link else None,
        received_at=message.received_at,
        message_id=message.message_id,
    )
