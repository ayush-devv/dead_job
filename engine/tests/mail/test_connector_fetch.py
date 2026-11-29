"""Read-only job-mail fetch and health over the fake IMAP/SMTP servers (E3, M4, ON7)."""

from __future__ import annotations

import smtplib
from datetime import timedelta

import pytest

from snoozehire.contracts.connectors import MailFilter, OtpRequest, SecretRef
from tests.mail.conftest import NOW, ConnectorFactory
from tests.mail.fakes import FakeGmail, MemorySecretStore, fake_settings, make_email


def _filter(**overrides: object) -> MailFilter:
    data: dict[str, object] = {"since": NOW - timedelta(hours=2)}
    data.update(overrides)
    return MailFilter.model_validate(data)


def _seed(gmail: FakeGmail) -> None:
    gmail.deliver(
        make_email(
            sender="no-reply@greenhouse-mail.io",
            subject="Thanks for applying to Acme Careers Testbed",
            text="We received your application.",
        ),
        received_at=NOW - timedelta(minutes=30),
    )
    gmail.deliver(
        make_email(sender="news@shop.example", subject="Big sale this weekend", text="50% off"),
        received_at=NOW - timedelta(minutes=20),
    )
    gmail.deliver(
        make_email(
            sender="recruiter@globex-labs.example",
            subject="Interview invitation: Backend Engineer",
            text="We would like to invite you to an interview.",
        ),
        received_at=NOW - timedelta(minutes=10),
    )
    gmail.deliver(
        make_email(sender="hr@clever.example", subject="Hello", text="lever.co lookalike"),
        received_at=NOW - timedelta(minutes=5),
    )
    gmail.deliver(
        make_email(sender="no-reply@greenhouse-mail.io", subject="Old update", text="old"),
        received_at=NOW - timedelta(days=3),
    )


async def test_fetch_by_domain_and_keyword(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    _seed(gmail)
    messages = await make_connector().fetch_job_mail(
        _filter(sender_domains=["greenhouse-mail.io", "lever.co"], subject_keywords=["interview"])
    )
    subjects = [m.subject for m in messages]
    assert subjects == [
        "Thanks for applying to Acme Careers Testbed",
        "Interview invitation: Backend Engineer",
    ]
    assert messages[0].from_address == "no-reply@greenhouse-mail.io"
    assert "received your application" in messages[0].text


async def test_fetch_never_marks_read(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    _seed(gmail)
    await make_connector().fetch_job_mail(_filter())
    inbox = gmail.imap.folder("INBOX") or []
    assert inbox
    assert all("\\Seen" not in m.flags for m in inbox)
    assert gmail.imap.commands_matching(r"^EXAMINE")
    assert not gmail.imap.commands_matching(r"^SELECT")
    fetches = gmail.imap.commands_matching(r"^UID FETCH")
    assert fetches
    assert all("BODY.PEEK[" in c for c in fetches)


async def test_since_is_precise_and_max_messages_keeps_newest(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    _seed(gmail)
    messages = await make_connector().fetch_job_mail(_filter(max_messages=2))
    assert [m.subject for m in messages] == [
        "Interview invitation: Backend Engineer",
        "Hello",
    ]


async def test_exact_sender_address(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    _seed(gmail)
    messages = await make_connector().fetch_job_mail(
        _filter(sender_addresses=["recruiter@globex-labs.example"])
    )
    assert [m.from_address for m in messages] == ["recruiter@globex-labs.example"]


async def test_missing_message_id_gets_stable_id(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    raw = (
        b"From: hr@initech.example\r\nTo: asha.test@example.com\r\n"
        b"Subject: Your application\r\nDate: Sun, 29 Nov 2026 09:00:00 +0000\r\n\r\nHello\r\n"
    )
    gmail.imap.add(raw, internal_date=NOW - timedelta(minutes=50))
    first = await make_connector().fetch_job_mail(_filter())
    second = await make_connector().fetch_job_mail(_filter())
    assert first[0].message_id == second[0].message_id
    assert first[0].message_id.startswith("<sh-")


async def test_health_ok(make_connector: ConnectorFactory) -> None:
    health = await make_connector().health()
    assert health.ok, health.detail
    assert health.name == "gmail_imap"


async def test_health_reports_bad_password_without_leaking(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    ref = SecretRef(member_id="asha", name="mail/app_password")
    health = await make_connector(secrets=MemorySecretStore({ref.uri: "nope-secret"})).health()
    assert not health.ok
    assert "nope-secret" not in health.detail
    assert "login failed" in health.detail


async def test_health_missing_secret(make_connector: ConnectorFactory) -> None:
    health = await make_connector(secrets=MemorySecretStore()).health()
    assert not health.ok
    assert "secret_unavailable" in health.detail


async def test_health_smtp_down(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    health = await make_connector(settings=fake_settings(gmail, smtp_port=1)).health()
    assert not health.ok
    assert "smtp" in health.detail


async def test_unauthenticated_inbound_reaches_inbox_like_an_mx(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    """The testbed portal sends its OTP mail without logging in (the e2e OTP path)."""
    message = make_email(
        sender="otp@acme-careers.example",
        subject="Your code",
        text="Your verification code is 864213",
    )
    other = make_email(sender="otp@acme-careers.example", subject="x", to="bob@example.org")
    with smtplib.SMTP(gmail.smtp.host, gmail.smtp.port, timeout=5) as client:
        client.send_message(message)
        with pytest.raises(smtplib.SMTPRecipientsRefused):
            client.send_message(other)  # no open relay
    inbox = gmail.imap.folder("INBOX") or []
    assert len(inbox) == 1
    request = OtpRequest(
        member_id="asha",
        opportunity_id="opp-1",
        sender_domains=["acme-careers.example"],
        requested_at=inbox[0].internal_date - timedelta(seconds=5),
        max_reads=1,
    )
    result = await make_connector().fetch_otp(request)
    assert result.found
