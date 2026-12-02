"""Mail on the live view: the mail monitor's store announces a new message by its
category only (never its subject or sender), once, and the mailbox counts today's
messages by category."""

from __future__ import annotations

from datetime import UTC, datetime

from snoozehire.app.modules import SqlInboxEvents, SqlMailCounts
from snoozehire.contracts.connectors import InboxChannel, InboxEvent, MessageClass
from snoozehire.live import LiveBoard
from snoozehire.store.db import Database


def _mail(external_id: str, kind: MessageClass | None, at: datetime) -> InboxEvent:
    return InboxEvent(
        member_id="asha",
        channel=InboxChannel.EMAIL,
        external_id=external_id,
        sender="talent@example.com",
        subject="Interview with the hiring team: secret-subject",
        received_at=at,
        classification=kind,
    )


async def test_new_mail_is_announced_once_by_category_only(db: Database) -> None:
    board = LiveBoard()
    events = SqlInboxEvents(db, live=board)
    mail = _mail("<one@example.com>", MessageClass.INTERVIEW, datetime(2026, 12, 2, 9, tzinfo=UTC))
    await events.add(mail)
    await events.add(mail)  # the same message again: stored once, announced once
    await events.add(_mail("<two@example.com>", None, datetime(2026, 12, 2, 10, tzinfo=UTC)))
    seen = board.events("asha")
    assert [(e.kind, e.name, e.status) for e in seen] == [
        ("mail", "interview", "new"),
        ("mail", "other", "new"),
    ]
    text = repr(seen)
    assert "secret-subject" not in text
    assert "talent@example.com" not in text
    assert board.active("asha") is None


async def test_the_mailbox_counts_todays_mail_by_category(db: Database) -> None:
    events = SqlInboxEvents(db)
    await events.add(
        _mail("<old@example.com>", MessageClass.REJECTION, datetime(2026, 12, 1, 23, tzinfo=UTC))
    )
    await events.add(
        _mail("<a@example.com>", MessageClass.OTP, datetime(2026, 12, 2, 8, tzinfo=UTC))
    )
    await events.add(
        _mail("<b@example.com>", MessageClass.OTP, datetime(2026, 12, 2, 9, tzinfo=UTC))
    )
    await events.add(_mail("<c@example.com>", None, datetime(2026, 12, 2, 10, tzinfo=UTC)))
    counts = await SqlMailCounts(db).counts_since("asha", datetime(2026, 12, 2, tzinfo=UTC))
    assert counts == {"otp": 2, "other": 1}
    assert await SqlMailCounts(db).counts_since("bob", datetime(2026, 12, 2, tzinfo=UTC)) == {}
