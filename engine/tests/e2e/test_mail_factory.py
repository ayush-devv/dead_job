"""The engine's default mail connector factory follows the member's config (M1, ON3).

Every path that needs the mailbox (OTP fill in each apply session, the mail monitor,
outreach, the digest, the console health probe) asks ``Engine.mail`` on every run. A
member who finishes the Gmail step after the engine started, or changes the address or
the IMAP/SMTP settings, gets a matching connector on the next call, without a restart
("changes apply on the next run", docs/user/configuration.md). Nothing here connects to
a mail server: building a connector opens no socket.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.config import FileConfigProvider
from snoozehire.contracts.config import MailConfig, RunMode, SnoozeHireConfig
from snoozehire.contracts.driver import FakeDriver
from snoozehire.mail.connector import ImapSmtpConnector
from tests.e2e.conftest import MEMBER
from tests.spine.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

ADDRESS = "asha.test@example.com"


@dataclass
class Setup:
    engine: Engine
    configs: FileConfigProvider

    def save_mail(self, **mail: object) -> None:
        """Save Asha's config file with this ``mail`` section, as the console does."""
        self.configs.save(SnoozeHireConfig(member_id=MEMBER, mail=MailConfig.model_validate(mail)))


@pytest.fixture
async def setup(tmp_path: Path) -> AsyncIterator[Setup]:
    configs = FileConfigProvider(tmp_path / "data", mode=RunMode.LAPTOP)
    configs.save(SnoozeHireConfig(member_id=MEMBER))  # mail not set up yet
    engine = build_engine(
        EngineSettings(data_dir=tmp_path / "data"),
        configs=configs,
        driver=FakeDriver(),
        secrets=MemorySecretStore({(MEMBER, "mail/app_password"): "app-password-test"}),
    )
    await engine.prepare(migrate=False)
    try:
        yield Setup(engine, configs)
    finally:
        await engine.close()


async def test_enabling_mail_after_a_first_call_gives_a_connector(setup: Setup) -> None:
    """The mail monitor tick or a session open asked before the Gmail step: "no mail"
    is not remembered, so the next call after the member saves the step has a mailbox."""
    assert setup.engine.mail(MEMBER) is None
    assert setup.engine.outreach.sender(MEMBER) is None

    setup.save_mail(enabled=True, address=ADDRESS)

    connector = setup.engine.mail(MEMBER)
    assert isinstance(connector, ImapSmtpConnector)
    assert connector.settings.address == ADDRESS
    # The outreach sender, the digest and OTP fill all see it on their next run.
    assert setup.engine.outreach.sender(MEMBER) is not None


async def test_an_unchanged_config_keeps_the_same_connector(setup: Setup) -> None:
    """Same ``mail`` section, same object: the outreach sender built on it keeps its
    send lock and sent log (O4)."""
    setup.save_mail(enabled=True, address=ADDRESS)
    first = setup.engine.mail(MEMBER)
    assert first is not None
    assert setup.engine.mail(MEMBER) is first
    sender = setup.engine.outreach.sender(MEMBER)
    assert sender is not None
    assert setup.engine.outreach.sender(MEMBER) is sender


async def test_changed_mail_settings_rebuild_the_connector(setup: Setup) -> None:
    setup.save_mail(enabled=True, address=ADDRESS)
    first = setup.engine.mail(MEMBER)
    assert isinstance(first, ImapSmtpConnector)

    setup.save_mail(enabled=True, address=ADDRESS, smtp_host="smtp.example.com", smtp_port=587)
    second = setup.engine.mail(MEMBER)
    assert isinstance(second, ImapSmtpConnector)
    assert second is not first
    assert (second.settings.smtp_host, second.settings.smtp_port) == ("smtp.example.com", 587)

    setup.save_mail(enabled=True, address="asha.other@example.com")
    third = setup.engine.mail(MEMBER)
    assert isinstance(third, ImapSmtpConnector)
    assert third.settings.address == "asha.other@example.com"


async def test_disabling_mail_turns_the_connector_off(setup: Setup) -> None:
    setup.save_mail(enabled=True, address=ADDRESS)
    assert setup.engine.mail(MEMBER) is not None
    setup.save_mail(enabled=False, address=ADDRESS)
    assert setup.engine.mail(MEMBER) is None
    setup.save_mail(enabled=True, address=ADDRESS)
    assert setup.engine.mail(MEMBER) is not None
