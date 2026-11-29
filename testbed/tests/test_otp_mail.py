"""Verification mail goes out over plain SMTP like a real ATS (B4, BF4, ADR-0006)."""

from __future__ import annotations

import re
from collections.abc import Callable
from email.message import EmailMessage

import httpx
import pytest

from testbed import (
    JOB_FOR,
    OTP_SENDER_ADDRESS,
    OTP_SENDER_DOMAIN,
    MemoryMailer,
    Scenario,
    SmtpMailer,
    Step,
    Testbed,
)
from testbed.mailer import LINK_SUBJECT
from testbed.signals import OTP_SUBJECT
from testbed.walker import ASHA_PERSONAL, Walker

from .conftest import BASE_URL
from .smtp_sink import SmtpSink, free_port

EMAIL = ASHA_PERSONAL["email"]
# The same rule the mail module uses: the code follows an OTP phrase (B4).
CODE_AFTER_PHRASE = re.compile(r"verification code\D{0,40}?(\d{6})", re.IGNORECASE)


def _body(message: EmailMessage, subtype: str) -> str:
    part = message.get_body(preferencelist=(subtype,))
    assert part is not None
    content: object = part.get_content()
    assert isinstance(content, str)
    return content


def _client(tb: Testbed) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=tb.app), base_url=BASE_URL)


async def _reach_verify(http: httpx.AsyncClient, tb: Testbed, job: str) -> Walker:
    walker = Walker(http, tb.state)
    await walker.start(job)
    await walker.personal()
    await walker.resume()
    await walker.questions()
    return walker


async def test_code_mail_over_smtp(make_testbed: Callable[..., Testbed]) -> None:
    with SmtpSink() as sink:
        tb = make_testbed(smtp_host="127.0.0.1", smtp_port=sink.port)
        assert isinstance(tb.mailer, SmtpMailer)
        async with _client(tb) as http:
            walker = await _reach_verify(http, tb, JOB_FOR[Scenario.STANDARD])
            page = await walker.get(Step.VERIFY)
            assert page.status_code == 200
            assert "We sent a 6-digit verification code" in page.text
            received = sink.messages
            assert len(received) == 1
            mail = received[0]
            assert mail.mail_from == OTP_SENDER_ADDRESS
            assert mail.rcpt_tos == (EMAIL,)
            message = mail.parsed()
            assert message["From"] == f"Acme Careers <{OTP_SENDER_ADDRESS}>"
            assert message["To"] == EMAIL
            assert message["Subject"] == OTP_SUBJECT
            assert str(message["Message-ID"]).endswith(f"@{OTP_SENDER_DOMAIN}>")
            assert message["Date"]
            text_part = _body(message, "plain")
            match = CODE_AFTER_PHRASE.search(text_part)
            assert match is not None
            code = match.group(1)
            assert code == tb.state.latest_code(EMAIL)
            assert code in _body(message, "html")
            # The engine types what it read from the mailbox; the portal accepts it.
            done = await walker.post(Step.VERIFY, {"verification_code": code})
            assert done.status_code == 303


async def test_link_mail_over_smtp(make_testbed: Callable[..., Testbed]) -> None:
    with SmtpSink() as sink:
        tb = make_testbed(smtp_host="127.0.0.1", smtp_port=sink.port)
        async with _client(tb) as http:
            walker = await _reach_verify(http, tb, JOB_FOR[Scenario.OTP_LINK])
            await walker.get(Step.VERIFY)
            message = sink.messages[0].parsed()
            assert message["Subject"] == LINK_SUBJECT
            link = tb.state.latest_link(EMAIL)
            assert link is not None
            assert link in _body(message, "plain")
            assert f'href="{link}"' in _body(message, "html")
            assert "verify" in link
            opened = await walker.client.get(link)
            assert opened.status_code == 303
            assert walker.record.email_verified


async def test_smtp_failure_is_shown_and_recorded(make_testbed: Callable[..., Testbed]) -> None:
    tb = make_testbed(smtp_host="127.0.0.1", smtp_port=free_port(), smtp_timeout_s=2.0)
    async with _client(tb) as http:
        walker = await _reach_verify(http, tb, JOB_FOR[Scenario.STANDARD])
        page = await walker.get(Step.VERIFY)
        assert page.status_code == 200
        assert "We could not send the email" in page.text
        sent = tb.state.sent_emails(EMAIL)
        assert len(sent) == 1
        assert not sent[0].delivered
        assert sent[0].error
        assert walker.record.otp is None, "no challenge without a delivered email"
        # Every visit retries the send; resend reports the failure as 503.
        await walker.get(Step.VERIFY)
        assert len(tb.state.sent_emails(EMAIL)) == 2
        resend = await walker.post("verify/resend", {})
        assert resend.status_code == 503


async def test_memory_mailer_keeps_messages(testbed: Testbed, walker: Walker) -> None:
    assert isinstance(testbed.mailer, MemoryMailer)
    await walker.start(JOB_FOR[Scenario.STANDARD])
    await walker.personal()
    await walker.resume()
    await walker.questions()
    await walker.get(Step.VERIFY)
    await walker.get(Step.VERIFY)
    messages = testbed.mailer.messages
    assert len(messages) == 1, "revisiting the page does not send again"
    assert messages[0]["To"] == EMAIL


@pytest.mark.parametrize("name", ["Asha", ""])
def test_greeting(name: str) -> None:
    from datetime import UTC, datetime

    from testbed.mailer import OtpEmail, build_code_email

    details = OtpEmail(
        to=EMAIL,
        first_name=name,
        job_title="Backend Engineer II",
        requisition_id="TB-0001",
        sender_name="Acme Careers",
        sender_address=OTP_SENDER_ADDRESS,
        sent_at=datetime(2026, 11, 29, tzinfo=UTC),
        message_token="abc",
        ttl_minutes=10,
    )
    message = build_code_email(details, "123456")
    body = _body(message, "plain")
    assert body.startswith(f"Hi {name}," if name else "Hi,")
    assert "Your verification code is 123456." in body
    assert message["Message-ID"] == f"<abc@{OTP_SENDER_DOMAIN}>"
