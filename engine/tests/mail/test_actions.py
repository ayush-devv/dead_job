"""Action items and deadlines (E5)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from snoozehire.contracts.connectors import ActionItemKind, MailMessage, MessageClass
from snoozehire.mail.actions import extract_action_items, find_links, parse_deadline

# Sunday 29 November 2026, 10:00 UTC
AT = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)


def _m(text: str, *, subject: str = "Next steps", html: str | None = None) -> MailMessage:
    return MailMessage(
        message_id="<a@x>",
        from_address="no-reply@greenhouse-mail.io",
        subject=subject,
        received_at=AT,
        text=text,
        html=html,
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Please complete it within 72 hours.", AT + timedelta(hours=72)),
        ("The link expires in 3 days", AT + timedelta(days=3)),
        ("Complete the test within 3 days of receiving this email", AT + timedelta(days=3)),
        ("Please submit within two weeks.", AT + timedelta(weeks=2)),
        ("Submit within 2 business days", datetime(2026, 12, 1, 10, 0, tzinfo=UTC)),
        ("Please finish by Friday.", datetime(2026, 12, 4, 23, 59, tzinfo=UTC)),
        ("Deadline: 5 December 2026", datetime(2026, 12, 5, 23, 59, tzinfo=UTC)),
        ("Complete it before December 7th, 2026.", datetime(2026, 12, 7, 23, 59, tzinfo=UTC)),
        ("The invite is valid until 2026-12-03.", datetime(2026, 12, 3, 23, 59, tzinfo=UTC)),
        ("Please reply by Jan 4", datetime(2027, 1, 4, 23, 59, tzinfo=UTC)),
        ("We hope to hear from you soon.", None),
        ("Sent by the Acme team on 1 November 2026", None),
    ],
)
def test_parse_deadline(text: str, expected: datetime | None) -> None:
    assert parse_deadline(text, AT) == expected


def test_parse_deadline_picks_earliest() -> None:
    text = "Finish by 10 December 2026. The link expires within 48 hours."
    assert parse_deadline(text, AT) == AT + timedelta(hours=48)


def test_parse_deadline_in_member_zone() -> None:
    zone = ZoneInfo("Asia/Kolkata")
    deadline = parse_deadline("Please finish by Friday.", AT, zone)
    assert deadline == datetime(2026, 12, 4, 23, 59, tzinfo=zone)


def test_hackerrank_assessment_with_deadline() -> None:
    html = (
        '<p>Start here: <a href="https://www.hackerrank.com/tests/abc123/login?b=x">Begin</a></p>'
    )
    message = _m("Please complete the HackerRank test within 72 hours.", html=html)
    items = extract_action_items(message, MessageClass.ASSESSMENT)
    assert len(items) == 1
    item = items[0]
    assert item.kind is ActionItemKind.CODING_ASSESSMENT
    assert item.platform == "hackerrank"
    assert item.url == "https://www.hackerrank.com/tests/abc123/login?b=x"
    assert item.deadline == AT + timedelta(hours=72)


@pytest.mark.parametrize(
    ("url", "platform"),
    [
        ("https://app.codility.com/test/xyz", "codility"),
        ("https://app.codesignal.com/invite/xyz", "codesignal"),
        ("https://assessment.hackerearth.com/challenges/x", "hackerearth"),
        ("https://tests.mettl.com/authenticateKey/x", "mettl"),
    ],
)
def test_platforms(url: str, platform: str) -> None:
    items = extract_action_items(_m(f"Your test: {url}"), MessageClass.ASSESSMENT)
    assert [i.platform for i in items] == [platform]


def test_take_home_without_platform() -> None:
    items = extract_action_items(
        _m("Attached is a take-home assignment, due by Friday."), MessageClass.ASSESSMENT
    )
    assert [i.kind for i in items] == [ActionItemKind.TAKE_HOME]
    assert items[0].deadline == datetime(2026, 12, 4, 23, 59, tzinfo=UTC)


def test_scheduling_link_and_availability() -> None:
    linked = extract_action_items(
        _m("Pick a slot: https://calendly.com/initech-hiring/30min"), MessageClass.INTERVIEW
    )
    assert linked[0].kind is ActionItemKind.SCHEDULE_INTERVIEW
    assert linked[0].url == "https://calendly.com/initech-hiring/30min"
    plain = extract_action_items(
        _m("Please share your availability for next week."), MessageClass.INTERVIEW
    )
    assert plain[0].kind is ActionItemKind.SCHEDULE_INTERVIEW
    assert plain[0].url is None


def test_identity_and_complete_application() -> None:
    identity = extract_action_items(
        _m("Please confirm your identity to continue."), MessageClass.ACTION_NEEDED
    )
    assert [i.kind for i in identity] == [ActionItemKind.CONFIRM_IDENTITY]
    complete = extract_action_items(
        _m("Please complete your application by 3 December 2026."), MessageClass.ACTION_NEEDED
    )
    assert [i.kind for i in complete] == [ActionItemKind.COMPLETE_APPLICATION]
    assert complete[0].deadline == datetime(2026, 12, 3, 23, 59, tzinfo=UTC)


def test_no_items_for_plain_acknowledgement() -> None:
    assert (
        extract_action_items(_m("We received your application."), MessageClass.ACKNOWLEDGEMENT)
        == []
    )


def test_find_links_dedupes() -> None:
    message = _m("See https://a.example/x.", html='<a href="https://a.example/x">x</a>')
    assert find_links(message) == ["https://a.example/x"]
