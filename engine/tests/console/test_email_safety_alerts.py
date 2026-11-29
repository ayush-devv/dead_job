"""Safety alerts reach a member whose only channel is email, through the real policy
service and the real mail connector (H7, E6, ADR-0006, BUILD_BRIEF rule 3).

The kill switch and the pauses must stop everything except the alerts that report them:
a KILL_SWITCH or PAUSED email goes out at once (digest or not), while an offer alert or
the digest stays held. The bypass is the policy's own decision and only for the
member's configured address.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from snoozehire.config import StaticConfigProvider
from snoozehire.console.memory import InMemoryConfigStore
from snoozehire.contracts.config import (
    AutonomyConfig,
    CapsConfig,
    MailConfig,
    NotifyConfig,
    SnoozeHireConfig,
)
from snoozehire.contracts.connectors import MailConnector, Notification, NotificationKind
from snoozehire.contracts.errors import PolicyRefused
from snoozehire.contracts.policy import (
    IdempotencyKey,
    ModuleName,
    PauseReason,
    PolicyRefusal,
    SelfNotice,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.sent_log import InMemorySentLog
from snoozehire.notify.dispatcher import NotificationDispatcher
from snoozehire.notify.email_digest import EmailNotifier, InMemoryDigestQueue
from snoozehire.notify.log import InMemoryNotificationLog
from snoozehire.policy.service import SqlPolicyService
from snoozehire.store.db import Database
from tests.contracts.fakes import InMemoryAuditSink
from tests.mail.fakes import ASHA_EMAIL, FakeGmail, fake_settings

MEMBER = "asha"
NOW = datetime(2026, 11, 29, 4, 0, tzinfo=UTC)


def _config(**overrides: object) -> SnoozeHireConfig:
    data: dict[str, object] = {
        "member_id": MEMBER,
        "timezone": "Asia/Kolkata",
        "mail": MailConfig(enabled=True, address=ASHA_EMAIL),
        "notify": NotifyConfig(email_digest=True, digest_hour=8),
    }
    data.update(overrides)
    return SnoozeHireConfig.model_validate(data)


@dataclass
class Rig:
    gmail: FakeGmail
    db: Database
    policy: SqlPolicyService
    notifier: EmailNotifier
    dispatcher: NotificationDispatcher


@pytest.fixture
def gmail() -> Iterator[FakeGmail]:
    with FakeGmail() as account:
        yield account


async def _rig(gmail: FakeGmail, tmp_path: Path, config: SnoozeHireConfig) -> Rig:
    db = Database.for_sqlite_file(tmp_path / "policy.db")
    await db.create_all()
    policy = SqlPolicyService(db, StaticConfigProvider([config]), clock=lambda: NOW)
    connector = ImapSmtpConnector(
        MEMBER,
        fake_settings(gmail),
        gmail.secrets(MEMBER),
        PolicyOtpGate(policy),
        sent_log=InMemorySentLog(),
        clock=lambda: NOW,
    )

    async def mail_for(member_id: str) -> MailConnector:
        assert member_id == MEMBER
        return connector

    notifier = EmailNotifier(
        configs=InMemoryConfigStore([config]),
        mail_for=mail_for,
        policy=policy,
        queue=InMemoryDigestQueue(),
        clock=lambda: NOW,
    )
    dispatcher = NotificationDispatcher(
        log=InMemoryNotificationLog(),
        kill_switch=policy.kill_switch,
        audit=InMemoryAuditSink(),
        channels=[notifier],
        clock=lambda: NOW,
    )
    return Rig(gmail=gmail, db=db, policy=policy, notifier=notifier, dispatcher=dispatcher)


@pytest.fixture
async def rig(gmail: FakeGmail, tmp_path: Path) -> AsyncGenerator[Rig]:
    made = await _rig(gmail, tmp_path, _config())
    yield made
    await made.db.dispose()


def _note(kind: NotificationKind, key: str) -> Notification:
    return Notification(
        member_id=MEMBER, kind=kind, title=f"SnoozeHire {kind.value}", dedupe_key=key
    )


def _subjects(gmail: FakeGmail) -> list[str]:
    return [str(m.parsed()["Subject"]) for m in gmail.smtp.messages]


async def test_kill_switch_alert_is_mailed_while_the_switch_is_engaged(rig: Rig) -> None:
    await rig.policy.kill_switch.engage(member_id=MEMBER, reason="member stop", actor="cli")

    killed = await rig.notifier.notify(_note(NotificationKind.KILL_SWITCH, "kill:1"))
    offer = await rig.notifier.notify(_note(NotificationKind.OFFER, "offer:1"))

    assert killed.delivered, killed.detail
    assert offer.detail == "policy:kill_switch"  # everything else stays stopped
    assert _subjects(rig.gmail) == ["[SnoozeHire] SnoozeHire kill_switch"]
    received = rig.gmail.smtp.messages[0]
    assert received.rcpt_to == [ASHA_EMAIL]  # the member's own address only


async def test_pause_alert_goes_out_instantly_even_with_the_digest_on(rig: Rig) -> None:
    """A LinkedIn warning pauses every module, monitor included (browser/linkedin.py)."""
    await rig.policy.pause(MEMBER, None, PauseReason.LINKEDIN_WARNING, "warning page")

    paused = await rig.notifier.notify(_note(NotificationKind.PAUSED, "pause:1"))
    digest = await rig.notifier.send_digest(MEMBER)

    assert paused.delivered, paused.detail
    assert digest.detail == "policy:module_paused"  # routine mail is still held
    assert _subjects(rig.gmail) == ["[SnoozeHire] SnoozeHire paused"]


async def test_dispatcher_delivers_safety_alerts_by_email_while_killed(rig: Rig) -> None:
    await rig.policy.kill_switch.engage(member_id=None, reason="admin stop", actor="admin:test")

    results = await rig.dispatcher.notify(_note(NotificationKind.KILL_SWITCH, "kill:2"))
    held = await rig.dispatcher.notify(_note(NotificationKind.INTERVIEW, "interview:2"))

    email = next(r for r in results if r.channel == "email")
    assert email.delivered, email.detail
    assert next(r for r in held if r.channel == "email").detail == "kill_switch"
    assert len(rig.gmail.smtp.messages) == 1


async def test_safety_alert_is_still_mailed_once(rig: Rig) -> None:
    await rig.policy.kill_switch.engage(member_id=MEMBER, reason="stop", actor="cli")
    first = await rig.notifier.notify(_note(NotificationKind.KILL_SWITCH, "kill:3"))
    again = await rig.notifier.notify(_note(NotificationKind.KILL_SWITCH, "kill:3"))
    assert first.delivered
    assert again.detail == "policy:idempotency_conflict"
    assert len(rig.gmail.smtp.messages) == 1


def _self_notice(recipient: str, notice: SelfNotice = SelfNotice.SAFETY) -> SideEffectRequest:
    return SideEffectRequest(
        kind=SideEffectKind.SEND_EMAIL,
        member_id=MEMBER,
        module=ModuleName.MONITOR,
        idempotency_key=IdempotencyKey(
            kind=SideEffectKind.SEND_EMAIL, member_id=MEMBER, parts=("notify", recipient)
        ),
        recipient=recipient,
        self_notice=notice,
    )


async def test_the_bypass_is_only_for_the_members_own_address(rig: Rig) -> None:
    await rig.policy.kill_switch.engage(member_id=MEMBER, reason="stop", actor="cli")
    with pytest.raises(PolicyRefused) as refused:
        await rig.policy.authorize(_self_notice("hiring@globex-labs.example"))
    assert refused.value.refusal is PolicyRefusal.NOT_ALLOWLISTED
    own = await rig.policy.authorize(_self_notice(ASHA_EMAIL.upper()))
    await rig.policy.complete(own, SideEffectOutcome.DONE)
    status = await rig.policy.key_status(MEMBER, own.request.idempotency_key or "")
    assert status == "done"  # still keyed (R1)


async def test_a_routine_self_notice_still_obeys_the_kill_switch(rig: Rig) -> None:
    await rig.policy.kill_switch.engage(member_id=MEMBER, reason="stop", actor="cli")
    decision = await rig.policy.check(_self_notice(ASHA_EMAIL, SelfNotice.ROUTINE))
    assert decision.refusal is PolicyRefusal.KILL_SWITCH


async def test_self_notices_are_not_outreach(gmail: FakeGmail, tmp_path: Path) -> None:
    """No emails_per_day charge (S6) and no outreach_send switch for mail to oneself."""
    config = _config(
        caps=CapsConfig(emails_per_day=0), autonomy=AutonomyConfig(outreach_send=False)
    )
    rig = await _rig(gmail, tmp_path, config)
    try:
        offer = await rig.notifier.notify(_note(NotificationKind.OFFER, "offer:9"))
        assert offer.delivered, offer.detail
        budgets = {b.kind for b in await rig.policy.budget_status(MEMBER) if b.used}
        assert not budgets
    finally:
        await rig.db.dispose()


def test_a_self_notice_must_be_a_plain_send_to_one_recipient() -> None:
    with pytest.raises(ValueError, match="self_notice"):
        SideEffectRequest(
            kind=SideEffectKind.SEND_EMAIL,
            member_id=MEMBER,
            module=ModuleName.MONITOR,
            idempotency_key=IdempotencyKey.for_email(MEMBER, "c1", "default"),
            self_notice=SelfNotice.SAFETY,
        )
