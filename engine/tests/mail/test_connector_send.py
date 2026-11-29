"""Idempotent SMTP sending over the fake SMTP server (O4, R1, M3, S3, rule 3)."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest
from pydantic import SecretStr

from snoozehire.contracts.connectors import OutgoingEmail, deterministic_message_id
from snoozehire.contracts.errors import IdempotencyConflict, KillSwitchEngaged, MemberScopeViolation
from snoozehire.contracts.policy import (
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.contracts.tools import SendStatus
from snoozehire.mail.connector import UNCERTAIN_PREFIX, send_outcome
from snoozehire.mail.sent_log import InMemorySentLog, JsonlSentLog, SentState
from snoozehire.mail.settings import MailServerSettings
from snoozehire.mail.smtp import SmtpOutcome, SmtpResult
from tests.contracts.fakes import InMemoryPolicy
from tests.mail.conftest import ConnectorFactory
from tests.mail.fakes import FakeGmail, fake_settings


def _email(
    *, contact: str = "contact-1", domain: str = "example.com", **overrides: object
) -> OutgoingEmail:
    key = IdempotencyKey.for_email("asha", contact, "default")
    data: dict[str, object] = {
        "member_id": "asha",
        "to": "hiring@globex-labs.example",
        "subject": "Backend Engineer role",
        "body_text": "Hi, I saw your post about the Backend Engineer role.",
        "message_id": deterministic_message_id(key, domain),
        "idempotency_key": key,
        "contact_id": contact,
    }
    data.update(overrides)
    return OutgoingEmail.model_validate(data)


async def test_send_delivers_with_deterministic_message_id(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    message = _email()
    result = await make_connector().send(message)
    assert result.status is SendStatus.SENT
    assert result.sent_at is not None
    assert len(gmail.smtp.messages) == 1
    received = gmail.smtp.messages[0].parsed()
    assert received["Message-ID"] == message.message_id
    assert received["From"] == "asha.test@example.com"
    assert gmail.smtp.messages[0].rcpt_to == ["hiring@globex-labs.example"]
    assert gmail.smtp.messages[0].authenticated_as == "asha.test@example.com"
    # Gmail keeps a copy in the sent folder.
    assert len(gmail.imap.folder("[Gmail]/Sent Mail") or []) == 1


async def test_second_send_is_duplicate_without_smtp_traffic(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    connector = make_connector()
    await connector.send(_email())
    connections = gmail.smtp.connections
    again = await connector.send(_email())
    assert again.status is SendStatus.DUPLICATE
    assert gmail.smtp.connections == connections
    assert len(gmail.smtp.messages) == 1


async def test_non_deterministic_message_id_is_refused(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    result = await make_connector().send(_email(message_id="<random@example.com>"))
    assert result.status is SendStatus.REFUSED
    assert gmail.smtp.connections == 0


async def test_other_member_is_refused(make_connector: ConnectorFactory) -> None:
    key = IdempotencyKey.for_email("bob", "c1", "default")
    message = _email(
        member_id="bob",
        idempotency_key=key,
        message_id=deterministic_message_id(key, "example.com"),
    )
    with pytest.raises(MemberScopeViolation):
        await make_connector().send(message)


async def test_header_injection_is_refused(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    result = await make_connector().send(_email(subject="Hello\r\nBcc: victim@example.org"))
    assert result.status is SendStatus.REFUSED
    assert gmail.smtp.connections == 0


async def test_refused_recipient_fails_and_can_be_retried(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    connector = make_connector()
    gmail.smtp.refuse_recipients.add("hiring@globex-labs.example")
    failed = await connector.send(_email())
    assert failed.status is SendStatus.FAILED
    assert not failed.detail.startswith(UNCERTAIN_PREFIX)
    assert send_outcome(failed) is SideEffectOutcome.NOT_PERFORMED
    gmail.smtp.refuse_recipients.clear()
    retried = await connector.send(_email())
    assert retried.status is SendStatus.SENT
    assert len(gmail.smtp.messages) == 1


async def test_temporary_data_failure_is_not_sent(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.smtp.fail_data = True
    result = await make_connector().send(_email())
    assert result.status is SendStatus.FAILED
    assert send_outcome(result) is SideEffectOutcome.NOT_PERFORMED


async def test_dropped_connection_after_data_is_uncertain_and_never_resent(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    log = InMemorySentLog()
    connector = make_connector(sent_log=log)
    gmail.smtp.drop_after_data = True
    result = await connector.send(_email())
    assert result.status is SendStatus.FAILED
    assert result.detail.startswith(UNCERTAIN_PREFIX)
    assert send_outcome(result) is SideEffectOutcome.UNCERTAIN
    record = await log.get("asha", _email().message_id)
    assert record is not None
    assert record.state is SentState.PENDING
    gmail.smtp.drop_after_data = False
    again = await connector.send(_email())
    # Still uncertain, never a duplicate: nobody knows whether the first one went out, so
    # the caller must keep the key consumed and must not record it as delivered (R1).
    assert again.status is SendStatus.FAILED
    assert again.detail.startswith(UNCERTAIN_PREFIX)
    assert send_outcome(again) is SideEffectOutcome.UNCERTAIN
    assert not gmail.smtp.messages
    still = await log.get("asha", _email().message_id)
    assert still is not None
    assert still.state is SentState.PENDING


async def test_wrong_password_is_not_sent(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.smtp.password = "rotated"
    result = await make_connector().send(_email())
    assert result.status is SendStatus.FAILED
    assert "login failed" in result.detail
    assert gmail.password not in result.detail


async def test_separate_sender_address(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    settings = fake_settings(gmail, sender_address="asha.outreach@example.net")
    message = _email(domain="example.net")
    result = await make_connector(settings=settings).send(message)
    assert result.status is SendStatus.SENT
    parsed = gmail.smtp.messages[0].parsed()
    assert parsed["From"] == "asha.outreach@example.net"
    assert gmail.smtp.messages[0].mail_from == "asha.outreach@example.net"


async def test_reply_headers(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    key = IdempotencyKey.for_email("asha", "contact-1", "default", sequence=1)
    message = _email(
        idempotency_key=key,
        message_id=deterministic_message_id(key, "example.com"),
        in_reply_to="<first@example.com>",
    )
    await make_connector().send(message)
    parsed = gmail.smtp.messages[0].parsed()
    assert parsed["In-Reply-To"] == "<first@example.com>"


async def test_attachments_only_from_member_dir(
    gmail: FakeGmail, make_connector: ConnectorFactory, tmp_path: Path
) -> None:
    member_dir = tmp_path / "asha"
    member_dir.mkdir()
    (member_dir / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
    (tmp_path / "secret.txt").write_text("not yours")
    connector = make_connector(member_dir=member_dir)
    ok = await connector.send(_email(attachments=["resume.pdf"]))
    assert ok.status is SendStatus.SENT
    parsed = gmail.smtp.messages[0].parsed()
    names = [part.get_filename() for part in parsed.iter_attachments()]
    assert names == ["resume.pdf"]
    escaped = await connector.send(_email(contact="contact-2", attachments=["../secret.txt"]))
    assert escaped.status is SendStatus.REFUSED
    assert len(gmail.smtp.messages) == 1


async def test_jsonl_sent_log_survives_restart(
    gmail: FakeGmail, make_connector: ConnectorFactory, tmp_path: Path
) -> None:
    path = tmp_path / "sent.jsonl"
    await make_connector(sent_log=JsonlSentLog(path)).send(_email())
    fresh = make_connector(sent_log=JsonlSentLog(path))
    again = await fresh.send(_email())
    assert again.status is SendStatus.DUPLICATE
    assert len(gmail.smtp.messages) == 1
    assert "Backend Engineer role" not in path.read_text()  # no subject or body in the log


class _FlakyTransport:
    """An SMTP transport stub that reports a fixed outcome."""

    def __init__(self, outcome: SmtpOutcome) -> None:
        self.outcome = outcome
        self.calls = 0

    def send(
        self, settings: MailServerSettings, password: SecretStr, message: EmailMessage
    ) -> SmtpResult:
        del settings, password, message
        self.calls += 1
        return SmtpResult(self.outcome, "stub")

    def check(self, settings: MailServerSettings, password: SecretStr) -> SmtpResult:
        del settings, password
        return SmtpResult(SmtpOutcome.SENT)


async def test_injected_transport(make_connector: ConnectorFactory) -> None:
    stub = _FlakyTransport(SmtpOutcome.UNCERTAIN)
    connector = make_connector(smtp=stub)
    first = await connector.send(_email())
    second = await connector.send(_email())
    assert send_outcome(first) is SideEffectOutcome.UNCERTAIN
    assert second.status is SendStatus.FAILED
    assert send_outcome(second) is SideEffectOutcome.UNCERTAIN
    assert stub.calls == 1


async def test_sent_is_a_duplicate_but_pending_is_uncertain(
    make_connector: ConnectorFactory,
) -> None:
    """Only a confirmed send is a duplicate; a pending entry stays uncertain (R1)."""
    log = InMemorySentLog()
    ok = _FlakyTransport(SmtpOutcome.SENT)
    sent = make_connector(smtp=ok, sent_log=log)
    assert (await sent.send(_email())).status is SendStatus.SENT
    again = await sent.send(_email())
    assert again.status is SendStatus.DUPLICATE
    assert send_outcome(again) is SideEffectOutcome.DONE
    lost = _FlakyTransport(SmtpOutcome.UNCERTAIN)
    other = make_connector(smtp=lost, sent_log=log)
    message = _email(contact="contact-2")
    await other.send(message)
    retry = await other.send(message)
    assert retry.status is not SendStatus.DUPLICATE
    assert send_outcome(retry) is SideEffectOutcome.UNCERTAIN
    assert ok.calls == 1
    assert lost.calls == 1


# ------------------------------------------------- the caller's policy pattern (rule 3)


async def _policy_send(
    policy: InMemoryPolicy, connector_send: ConnectorFactory, message: OutgoingEmail
) -> SendStatus:
    """What outreach's send_email handler does: authorize, send, complete."""
    request = SideEffectRequest(
        kind=SideEffectKind.SEND_EMAIL,
        member_id="asha",
        module=ModuleName.OUTREACH,
        idempotency_key=message.idempotency_key,
        charges=[BudgetCharge(kind=BudgetKind.EMAILS_PER_DAY)],
        autonomy=AutonomyAction.OUTREACH_SEND,
    )
    auth = await policy.authorize(request)
    result = await connector_send().send(message)
    await policy.complete(auth, send_outcome(result))
    return result.status


async def test_policy_pattern_consumes_key_and_blocks_duplicates(
    gmail: FakeGmail, make_connector: ConnectorFactory, policy: InMemoryPolicy
) -> None:
    assert await _policy_send(policy, make_connector, _email()) is SendStatus.SENT
    with pytest.raises(IdempotencyConflict):
        await _policy_send(policy, make_connector, _email())
    await policy.kill_switch.engage(member_id="asha", reason="stop", actor="member:asha")
    with pytest.raises(KillSwitchEngaged):
        await _policy_send(policy, make_connector, _email(contact="contact-9"))
    assert len(gmail.smtp.messages) == 1


async def test_policy_pattern_releases_key_on_provable_failure(
    gmail: FakeGmail, make_connector: ConnectorFactory, policy: InMemoryPolicy
) -> None:
    gmail.smtp.refuse_recipients.add("hiring@globex-labs.example")
    assert await _policy_send(policy, make_connector, _email()) is SendStatus.FAILED
    gmail.smtp.refuse_recipients.clear()
    assert await _policy_send(policy, make_connector, _email()) is SendStatus.SENT
