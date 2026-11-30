"""Email alerts and the daily digest go through the policy layer to the member's own
address only (E6, ADR-0008, BUILD_BRIEF rule 3)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from snoozehire.console.memory import InMemoryConfigStore
from snoozehire.contracts.config import MailConfig, NotifyConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import (
    MailMessage,
    Notification,
    NotificationKind,
    Priority,
    is_own_notice,
)
from snoozehire.contracts.errors import ConfigError
from snoozehire.contracts.policy import (
    BudgetKind,
    ModuleName,
    PauseReason,
    SideEffectKind,
    SideEffectOutcome,
)
from snoozehire.contracts.tools import SendStatus
from snoozehire.mail.rules import classify_by_rules
from snoozehire.notify.email_digest import (
    EmailNotifier,
    InMemoryDigestQueue,
    compose_digest,
    digest_due,
    local_date,
)
from tests.console.fakes import FakeMailConnector
from tests.contracts.fakes import InMemoryPolicy

ADDRESS = "asha.test@example.com"


async def test_alerts_and_digests_are_never_read_back_as_job_mail() -> None:
    """Both land in the member's own inbox: the mail monitor must skip them, or every
    tick re-alerts the last tick's alerts (seen live on 30 November 2026)."""
    s = Setup()
    await s.notifier.notify(
        _note(NotificationKind.ASSESSMENT, "mail:1", title="Assessment: Online assessment")
    )
    await s.notifier.send_digest("asha")
    assert len(s.mail.sent) == 2
    for sent in s.mail.sent:
        assert is_own_notice(sent.subject)
        verdict = classify_by_rules(
            MailMessage(
                message_id=sent.message_id,
                from_address=ADDRESS,
                subject=sent.subject,
                received_at=datetime(2026, 11, 29, 4, 0, tzinfo=UTC),
                text=sent.body_text,
            )
        )
        assert verdict.noise, sent.subject


async def test_alerts_are_readable_html_with_untrusted_text_escaped() -> None:
    s = Setup()
    body = (
        "From: careers@acme.example\nReceived: Mon 30 Nov 2026, 23:46 IST\n"
        "Due: Fri 04 Dec 2026, 23:59 IST\n\nComplete the <b>online</b> assessment."
    )
    await s.notifier.notify(
        _note(
            NotificationKind.ASSESSMENT,
            "mail:2",
            title="Assessment: Next step <script>alert(1)</script>",
            body=body,
            link="javascript:alert(1)",
        )
    )
    sent = s.mail.sent[0]
    assert "From: careers@acme.example" in sent.body_text  # plain text stays complete
    page = sent.body_html
    assert page is not None
    assert page.startswith("<!doctype html>")
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
    assert "&lt;b&gt;online&lt;/b&gt;" in page
    assert "javascript:" not in page  # only http(s) links become anchors
    assert ">Due</td>" in page
    assert "Fri 04 Dec 2026, 23:59 IST" in page
    assert ">Assessment</span>" in page  # the kind badge
    assert "http://127.0.0.1:8765/attention" in page  # laptop: the console link


def _config(
    *, digest: bool = True, mail: bool = True, tz: str = "Asia/Kolkata"
) -> SnoozeHireConfig:
    return SnoozeHireConfig(
        member_id="asha",
        timezone=tz,
        mail=MailConfig(enabled=mail, address=ADDRESS if mail else None),
        notify=NotifyConfig(email_digest=digest, digest_hour=8),
    )


class Setup:
    def __init__(
        self, config: SnoozeHireConfig | None = None, mail: FakeMailConnector | None = None
    ) -> None:
        self.policy = InMemoryPolicy(limits={BudgetKind.EMAILS_PER_DAY: 0})
        self.mail = mail or FakeMailConnector()
        self.queue = InMemoryDigestQueue()
        self.asked: list[str] = []
        self.open_error: Exception | None = None
        """Raised by the connector factory instead of returning the mailbox."""
        configs = InMemoryConfigStore([config or _config()])

        async def mail_for(member_id: str) -> FakeMailConnector:
            self.asked.append(member_id)
            if self.open_error is not None:
                raise self.open_error
            return self.mail

        self.notifier = EmailNotifier(
            configs=configs,
            mail_for=mail_for,
            policy=self.policy,
            queue=self.queue,
            message_domain="snoozehire.example.com",
            clock=lambda: datetime(2026, 11, 29, 4, 0, tzinfo=UTC),
        )


def _note(kind: NotificationKind, key: str | None = None, **extra: object) -> Notification:
    return Notification.model_validate(
        {
            "member_id": "asha",
            "kind": kind,
            "title": f"{kind.value} at Acme Testbed",
            "dedupe_key": key,
            **extra,
        }
    )


async def test_offer_is_mailed_now_through_policy() -> None:
    s = Setup()
    result = await s.notifier.notify(_note(NotificationKind.OFFER, "offer:opp-1", body="Details"))
    assert result.delivered
    assert result.detail == "sent"
    sent = s.mail.sent[0]
    assert str(sent.to) == ADDRESS
    assert sent.subject.startswith("[SnoozeHire] offer at Acme Testbed")
    assert "Details" in sent.body_text
    assert sent.message_id.endswith("@snoozehire.example.com>")
    assert sent.idempotency_key.kind is SideEffectKind.SEND_EMAIL
    authorization, outcome = s.policy.completed[0]
    assert outcome is SideEffectOutcome.DONE
    assert authorization.request.module is ModuleName.MONITOR
    # No outreach budget is charged: the cap is 0 and the alert still went out.
    assert authorization.request.charges == []


async def test_same_alert_is_mailed_once() -> None:
    s = Setup()
    await s.notifier.notify(_note(NotificationKind.INTERVIEW, "interview:opp-1"))
    second = await s.notifier.notify(_note(NotificationKind.INTERVIEW, "interview:opp-1"))
    assert not second.delivered
    assert second.detail == "policy:idempotency_conflict"
    assert len(s.mail.sent) == 1


async def test_kill_switch_and_pause_refuse_the_send() -> None:
    s = Setup()
    await s.policy.kill_switch.engage(member_id="asha", reason="test", actor="member:asha")
    killed = await s.notifier.notify(_note(NotificationKind.OFFER, "a"))
    assert killed.detail == "policy:kill_switch"
    assert s.mail.sent == []
    await s.policy.kill_switch.release(member_id="asha", actor="member:asha")
    await s.policy.pause("asha", ModuleName.MONITOR, PauseReason.MANUAL)
    paused = await s.notifier.notify(_note(NotificationKind.OFFER, "b"))
    assert paused.detail == "policy:module_paused"
    assert s.mail.sent == []
    assert s.asked == []  # the mailbox is never even opened


async def test_other_kinds_wait_for_the_digest() -> None:
    s = Setup()
    result = await s.notifier.notify(_note(NotificationKind.PARKED, "parked:1"))
    assert not result.delivered
    assert result.detail == "queued_for_digest"
    await s.notifier.notify(_note(NotificationKind.PARKED, "parked:1"))  # queued once
    await s.notifier.notify(
        _note(NotificationKind.ACTION_NEEDED, "act:1", link="https://hr.example.com/t")
    )
    assert s.mail.sent == []
    digest = await s.notifier.send_digest("asha", extra_lines=["Applied today: 3"])
    assert digest.delivered
    body = s.mail.sent[0].body_text
    assert s.mail.sent[0].subject == "[SnoozeHire] Daily summary for 2026-11-29"
    assert "2 update(s)" in body
    assert "Applied today: 3" in body
    assert "https://hr.example.com/t" in body
    assert await s.queue.drain("asha") == []


async def test_second_digest_the_same_day_is_refused_and_items_kept() -> None:
    s = Setup()
    await s.notifier.send_digest("asha")
    await s.notifier.notify(_note(NotificationKind.PARKED, "late"))
    again = await s.notifier.send_digest("asha")
    assert not again.delivered
    assert again.detail == "policy:idempotency_conflict"
    assert [n.dedupe_key for n in await s.queue.drain("asha")] == ["late"]


async def test_digest_off_and_mail_off() -> None:
    no_digest = Setup(_config(digest=False))
    assert (await no_digest.notifier.notify(_note(NotificationKind.PARKED))).detail == "digest_off"
    high = await no_digest.notifier.notify(
        _note(NotificationKind.RECRUITER_DM, priority=Priority.HIGH)
    )
    assert high.delivered  # high priority with no digest goes out at once
    assert (await no_digest.notifier.send_digest("asha")).detail == "digest_off"
    no_mail = Setup(_config(mail=False))
    assert (
        await no_mail.notifier.notify(_note(NotificationKind.OFFER))
    ).detail == "mail_not_configured"
    assert (await no_mail.notifier.send_digest("asha")).detail == "mail_not_configured"
    assert (await no_mail.notifier.send_digest("bo")).detail == "mail_not_configured"


async def test_connector_error_keeps_the_key_consumed() -> None:
    s = Setup(mail=FakeMailConnector(fail=True))
    result = await s.notifier.notify(_note(NotificationKind.OFFER, "x"))
    assert result.detail == "error:ConnectionError"
    assert s.policy.completed[0][1] is SideEffectOutcome.UNCERTAIN
    retry = await s.notifier.notify(_note(NotificationKind.OFFER, "x"))
    assert retry.detail == "policy:idempotency_conflict"


@pytest.mark.parametrize(
    ("kind", "key"),
    [
        (NotificationKind.OFFER, "offer:opp-1"),
        (NotificationKind.PARKED, "park:asha:opp-1:needs_answer"),  # HIGH, digest off
        (NotificationKind.KILL_SWITCH, "kill:asha"),  # a safety alert (H7)
    ],
)
async def test_missing_mailbox_releases_the_alert_key(kind: NotificationKind, key: str) -> None:
    """No mailbox set up yet: nothing was sent, so the alert's dedupe key stays free and
    the same alert goes out once the mailbox exists."""
    s = Setup(_config(digest=False))
    s.open_error = ConfigError("mail is not set up for this member")
    note = _note(kind, key, priority=Priority.HIGH)
    first = await s.notifier.notify(note)
    assert not first.delivered
    assert first.detail == "mail_not_configured"
    assert [outcome for _, outcome in s.policy.completed] == [SideEffectOutcome.NOT_PERFORMED]
    [(authorization, _)] = s.policy.completed
    assert authorization.request.idempotency_key is not None
    assert await s.policy.key_status("asha", authorization.request.idempotency_key) is None
    assert s.mail.sent == []

    s.open_error = None
    retry = await s.notifier.notify(note)
    assert retry.delivered, retry.detail
    assert len(s.mail.sent) == 1


async def test_error_opening_the_mailbox_releases_the_key() -> None:
    s = Setup()
    s.open_error = RuntimeError("vault locked")
    first = await s.notifier.notify(_note(NotificationKind.INTERVIEW, "interview:opp-2"))
    assert first.detail == "error:RuntimeError"
    assert s.policy.completed[0][1] is SideEffectOutcome.NOT_PERFORMED
    s.open_error = None
    retry = await s.notifier.notify(_note(NotificationKind.INTERVIEW, "interview:opp-2"))
    assert retry.delivered, retry.detail


async def test_digest_without_a_mailbox_keeps_the_day_and_the_items() -> None:
    s = Setup()
    await s.notifier.notify(_note(NotificationKind.PARKED, "parked:1"))
    s.open_error = ConfigError("mail is not set up for this member")
    missed = await s.notifier.send_digest("asha")
    assert not missed.delivered
    assert missed.detail == "mail_not_configured"
    assert s.policy.completed[0][1] is SideEffectOutcome.NOT_PERFORMED

    s.open_error = None
    later = await s.notifier.send_digest("asha")  # the same local day
    assert later.delivered, later.detail
    [digest] = s.mail.sent
    assert digest.subject == "[SnoozeHire] Daily summary for 2026-11-29"
    assert "parked at Acme Testbed" in digest.body_text
    assert await s.queue.drain("asha") == []


async def test_failed_send_releases_the_key() -> None:
    s = Setup(mail=FakeMailConnector(status=SendStatus.FAILED))
    first = await s.notifier.notify(_note(NotificationKind.OFFER, "y"))
    assert not first.delivered
    assert first.detail == "failed"
    assert s.policy.completed[0][1] is SideEffectOutcome.NOT_PERFORMED
    s.mail = FakeMailConnector()
    retry = await s.notifier.notify(_note(NotificationKind.OFFER, "y"))
    assert retry.delivered


async def test_notification_without_dedupe_key_uses_fingerprint() -> None:
    s = Setup()
    note = _note(NotificationKind.ASSESSMENT)
    assert (await s.notifier.notify(note)).delivered
    assert not (await s.notifier.notify(note)).delivered  # same notification object, same key


def test_compose_digest_flattens_untrusted_text() -> None:
    subject, body = compose_digest(
        [_note(NotificationKind.PARKED, body="line one\nBcc: evil@example.com")],
        day=date(2026, 11, 29),
    )
    assert "\n" not in subject
    assert "line one Bcc: evil@example.com" in body
    _, empty = compose_digest([], day=date(2026, 11, 29))
    assert "No new updates." in empty


@pytest.mark.parametrize(
    ("hour_utc", "last", "due"),
    [
        (1, None, False),  # 06:30 in Kolkata, before 08:00
        (3, None, True),  # 08:30 local
        (3, date(2026, 11, 29), False),  # already sent today
        (3, date(2026, 11, 28), True),
    ],
)
def test_digest_due(hour_utc: int, last: date | None, due: bool) -> None:
    now = datetime(2026, 11, 29, hour_utc, 0, tzinfo=UTC)
    assert digest_due(_config(), now, last) is due
    assert not digest_due(_config(digest=False), now, None)


def test_local_date_uses_member_time_zone() -> None:
    late_utc = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)  # 01:30 next day in Kolkata
    assert local_date(_config(), late_utc) == date(2026, 11, 30)
    assert local_date(_config(tz="UTC"), late_utc) == date(2026, 11, 29)
