"""Fixtures for the mail tests: a fake Gmail account, a policy, connectors."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import pytest

from snoozehire.contracts.connectors import SecretStore
from snoozehire.contracts.policy import BudgetKind
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import OtpReadGate, PolicyOtpGate
from snoozehire.mail.otp import OtpReadSchedule
from snoozehire.mail.sent_log import InMemorySentLog, SentLog
from snoozehire.mail.settings import MailServerSettings
from snoozehire.mail.smtp import SmtpTransport
from tests.contracts.fakes import InMemoryPolicy
from tests.mail.fakes import FakeGmail, fake_settings

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
"""A fixed 'now' for scoped OTP tests."""


class FakeClock:
    """A controllable clock; ``sleep`` advances it instead of waiting."""

    def __init__(self, start: datetime = NOW) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Advance the clock by ``seconds``."""
        self.sleeps.append(seconds)
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture
def gmail() -> Iterator[FakeGmail]:
    """A running fake Gmail account for Asha."""
    with FakeGmail() as account:
        yield account


@pytest.fixture
def policy() -> InMemoryPolicy:
    """A policy enforcing the default per-form OTP budget of 2 reads (BF4)."""
    return InMemoryPolicy(limits={BudgetKind.OTP_READS_PER_FORM: 2})


@pytest.fixture
def clock() -> FakeClock:
    """A fake clock starting at :data:`NOW`."""
    return FakeClock()


class ConnectorFactory(Protocol):
    """Builds a connector against the fake Gmail."""

    def __call__(
        self,
        *,
        settings: MailServerSettings | None = None,
        secrets: SecretStore | None = None,
        otp_gate: OtpReadGate | None = None,
        sent_log: SentLog | None = None,
        smtp: SmtpTransport | None = None,
        member_dir: Path | None = None,
        read_schedule: OtpReadSchedule | None = None,
    ) -> ImapSmtpConnector: ...


@pytest.fixture
def make_connector(gmail: FakeGmail, policy: InMemoryPolicy, clock: FakeClock) -> ConnectorFactory:
    """Build a connector against the fake Gmail with a fake clock (no real waiting)."""

    def build(
        *,
        settings: MailServerSettings | None = None,
        secrets: SecretStore | None = None,
        otp_gate: OtpReadGate | None = None,
        sent_log: SentLog | None = None,
        smtp: SmtpTransport | None = None,
        member_dir: Path | None = None,
        read_schedule: OtpReadSchedule | None = None,
    ) -> ImapSmtpConnector:
        return ImapSmtpConnector(
            "asha",
            settings or fake_settings(gmail),
            secrets or gmail.secrets(),
            otp_gate or PolicyOtpGate(policy),
            sent_log=sent_log if sent_log is not None else InMemorySentLog(),
            smtp=smtp,
            member_dir=member_dir,
            read_schedule=read_schedule or OtpReadSchedule((20.0, 60.0)),
            clock=clock,
            sleep=clock.sleep,
        )

    return build
