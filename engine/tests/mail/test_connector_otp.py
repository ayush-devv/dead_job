"""Scoped OTP fetch over the fake IMAP server (B4, BF4, M4, SEC1, rule 3)."""

from __future__ import annotations

import logging
from datetime import timedelta
from email.message import EmailMessage

import pytest

from snoozehire.contracts.config import AutonomyConfig
from snoozehire.contracts.connectors import MailConnector, OtpRequest, SecretRef
from snoozehire.contracts.errors import (
    AutonomyDisabled,
    BudgetExceeded,
    KillSwitchEngaged,
    MemberScopeViolation,
    ModulePaused,
)
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason, SideEffectKind
from snoozehire.contracts.tools import OtpKind
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from tests.contracts.fakes import InMemoryPolicy
from tests.mail.conftest import NOW, ConnectorFactory, FakeClock
from tests.mail.fakes import FakeGmail, MemorySecretStore, fake_settings, make_email

GREENHOUSE = "no-reply@greenhouse-mail.io"


def _request(**overrides: object) -> OtpRequest:
    data: dict[str, object] = {
        "member_id": "asha",
        "opportunity_id": "opp-1",
        "sender_domains": ["greenhouse-mail.io", "greenhouse.io"],
        "requested_at": NOW,
        "form_id": "apply-form",
    }
    data.update(overrides)
    return OtpRequest.model_validate(data)


def _otp_mail(code: str, *, sender: str = GREENHOUSE) -> EmailMessage:
    return make_email(
        sender=sender,
        sender_name="Acme Careers Testbed",
        subject="Your verification code",
        text=f"Hi Asha,\n\nYour verification code is {code}. It expires in 10 minutes.\n",
    )


async def test_connector_satisfies_the_protocol(make_connector: ConnectorFactory) -> None:
    connector = make_connector()
    assert isinstance(connector, MailConnector)
    assert connector.name == "gmail_imap"


async def test_finds_code_on_first_read_and_returns_it_as_secret(
    gmail: FakeGmail, make_connector: ConnectorFactory, clock: FakeClock
) -> None:
    gmail.deliver(
        make_email(
            sender=GREENHOUSE,
            subject="Your verification code",
            text="Your verification code is 482913.",
        ),
        received_at=NOW + timedelta(seconds=5),
    )
    result = await make_connector().fetch_otp(_request())
    assert result.found
    assert result.reads_used == 1
    assert result.code is not None
    assert result.code.get_secret_value() == "482913"
    assert "482913" not in repr(result)
    assert "482913" not in result.model_dump_json()
    assert clock.sleeps == [20.0]  # first read at +20 s (sizing section 6)
    assert gmail.imap.sessions == 1


async def test_found_on_second_read(
    gmail: FakeGmail, make_connector: ConnectorFactory, clock: FakeClock
) -> None:
    connector = make_connector()

    async def deliver_late(seconds: float) -> None:
        await FakeClock.sleep(clock, seconds)
        if len(clock.sleeps) == 2:  # the mail arrives between the two reads
            gmail.deliver(
                make_email(
                    sender=GREENHOUSE, subject="Code", text="Your one-time passcode: 771204"
                ),
                received_at=NOW + timedelta(seconds=45),
            )

    connector._sleep = deliver_late  # pyright: ignore[reportPrivateUsage]
    result = await connector.fetch_otp(_request())
    assert result.found
    assert result.reads_used == 2
    assert result.code is not None
    assert result.code.get_secret_value() == "771204"
    assert gmail.imap.sessions == 2


async def test_at_most_two_reads_then_not_found(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    result = await make_connector().fetch_otp(_request())
    assert not result.found
    assert result.code is None
    assert result.reads_used == 2
    assert gmail.imap.sessions == 2
    assert len(gmail.imap.commands_matching(r"^UID SEARCH")) == 2


async def test_max_reads_one_is_respected(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    result = await make_connector().fetch_otp(_request(max_reads=1))
    assert result.reads_used == 1
    assert gmail.imap.sessions == 1


async def test_ignores_other_senders_and_lookalike_domains(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    at = NOW + timedelta(seconds=5)
    gmail.deliver(_otp_mail("111111", sender="alerts@evil.example"), received_at=at)
    gmail.deliver(_otp_mail("222222", sender="no-reply@notgreenhouse-mail.io"), received_at=at)
    gmail.deliver(_otp_mail("333333", sender="x@greenhouse-mail.io.evil.example"), received_at=at)
    result = await make_connector().fetch_otp(_request(max_reads=1))
    assert not result.found


async def test_accepts_subdomain_of_sender_domain(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.deliver(
        _otp_mail("909090", sender="otp@mail.greenhouse-mail.io"),
        received_at=NOW + timedelta(seconds=3),
    )
    result = await make_connector().fetch_otp(_request(max_reads=1))
    assert result.found


async def test_a_named_employer_domain_also_supplies_the_code(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    """Seen live (Oracle Recruiting Cloud): the apply host is the platform's, the code
    comes from the employer's own domain, named exactly by the company."""
    request = _request(sender_domains=["oraclecloud.example"], sender_names=["acmeglobal"])
    gmail.deliver(
        _otp_mail("515151", sender="careers@mail.acmeglobal.example"),
        received_at=NOW + timedelta(seconds=3),
    )
    result = await make_connector().fetch_otp(request.model_copy(update={"max_reads": 1}))
    assert result.found
    assert result.code is not None
    assert result.code.get_secret_value() == "515151"


async def test_a_lookalike_of_the_employer_name_never_supplies_the_code(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    request = _request(sender_domains=["oraclecloud.example"], sender_names=["acmeglobal"])
    at = NOW + timedelta(seconds=3)
    gmail.deliver(_otp_mail("111111", sender="x@acmeglobalhr.example"), received_at=at)
    gmail.deliver(_otp_mail("222222", sender="x@notacmeglobal.example"), received_at=at)
    gmail.deliver(_otp_mail("333333", sender="x@acmeglobal.example.evil.test"), received_at=at)
    result = await make_connector().fetch_otp(request.model_copy(update={"max_reads": 1}))
    assert not result.found


async def test_ignores_mail_received_before_the_request_or_after_the_window(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.deliver(_otp_mail("123123"), received_at=NOW - timedelta(minutes=5))
    gmail.deliver(_otp_mail("456456"), received_at=NOW + timedelta(minutes=20))
    result = await make_connector().fetch_otp(_request(window_seconds=300))
    assert not result.found


async def test_newest_code_wins(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    gmail.deliver(_otp_mail("100001"), received_at=NOW + timedelta(seconds=2))
    gmail.deliver(_otp_mail("200002"), received_at=NOW + timedelta(seconds=9))
    result = await make_connector().fetch_otp(_request(max_reads=1))
    assert result.code is not None
    assert result.code.get_secret_value() == "200002"


async def test_verification_link_only_on_sender_domains(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    html = (
        '<p>Confirm your email</p><a href="https://evil.example/verify?t=1">x</a>'
        '<a href="https://boards.greenhouse.io/verify-email?token=abc123">Verify</a>'
    )
    gmail.deliver(
        make_email(sender=GREENHOUSE, subject="Verify your email", text="Verify", html=html),
        received_at=NOW + timedelta(seconds=4),
    )
    result = await make_connector().fetch_otp(_request(kind=OtpKind.LINK, max_reads=1))
    assert result.found
    assert result.code is None
    assert result.link is not None
    assert (
        result.link.get_secret_value() == "https://boards.greenhouse.io/verify-email?token=abc123"
    )


async def test_link_on_foreign_host_is_not_used(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    html = '<a href="https://evil.example/verify?token=abc">Verify</a>'
    gmail.deliver(
        make_email(sender=GREENHOUSE, subject="Verify", text="Verify", html=html),
        received_at=NOW + timedelta(seconds=4),
    )
    result = await make_connector().fetch_otp(_request(kind=OtpKind.LINK, max_reads=1))
    assert not result.found


async def test_reads_are_read_only(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    stored = gmail.deliver(_otp_mail("654321"), received_at=NOW + timedelta(seconds=5))
    await make_connector().fetch_otp(_request())
    assert "\\Seen" not in stored.flags
    assert gmail.imap.commands_matching(r"^EXAMINE")
    assert not gmail.imap.commands_matching(r"^SELECT")
    fetches = gmail.imap.commands_matching(r"^UID FETCH")
    assert fetches
    assert all("BODY.PEEK[" in c for c in fetches)


# ---------------------------------------------------------------- policy gate (rule 3)


async def test_every_read_goes_through_policy(
    gmail: FakeGmail, make_connector: ConnectorFactory, policy: InMemoryPolicy
) -> None:
    await make_connector().fetch_otp(_request())
    kinds = [auth.request.kind for auth, _ in policy.completed]
    assert kinds == [SideEffectKind.FETCH_OTP, SideEffectKind.FETCH_OTP]
    assert policy.used[("asha", BudgetKind.OTP_READS_PER_FORM, "opp-1:apply-form")] == 2


async def test_kill_switch_blocks_before_any_connection(
    gmail: FakeGmail, make_connector: ConnectorFactory, policy: InMemoryPolicy
) -> None:
    await policy.kill_switch.engage(member_id=None, reason="test", actor="admin:test")
    secrets = gmail.secrets()
    with pytest.raises(KillSwitchEngaged):
        await make_connector(secrets=secrets).fetch_otp(_request())
    assert gmail.imap.sessions == 0
    assert not gmail.imap.commands
    assert secrets.reads == 0  # the app password is not even decrypted


async def test_autonomy_off_refuses(gmail: FakeGmail) -> None:
    policy = InMemoryPolicy(
        limits={BudgetKind.OTP_READS_PER_FORM: 2}, autonomy=AutonomyConfig(otp=False)
    )
    clock = FakeClock()
    connector = ImapSmtpConnector(
        "asha",
        fake_settings(gmail),
        gmail.secrets(),
        PolicyOtpGate(policy),
        clock=clock,
        sleep=clock.sleep,
    )
    with pytest.raises(AutonomyDisabled):
        await connector.fetch_otp(_request())
    assert gmail.imap.sessions == 0


async def test_paused_apply_module_refuses(
    gmail: FakeGmail, make_connector: ConnectorFactory, policy: InMemoryPolicy
) -> None:
    await policy.pause("asha", ModuleName.APPLY, PauseReason.MANUAL)
    with pytest.raises(ModulePaused):
        await make_connector().fetch_otp(_request())
    assert gmail.imap.sessions == 0


async def test_per_form_budget_caps_reads_across_calls(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    connector = make_connector()
    first = await connector.fetch_otp(_request(max_reads=1))
    second = await connector.fetch_otp(_request(max_reads=2))  # only one read left
    assert first.reads_used == 1
    assert second.reads_used == 1
    with pytest.raises(BudgetExceeded):
        await connector.fetch_otp(_request())
    assert gmail.imap.sessions == 2
    # Another form of the same opportunity has its own budget.
    other = await connector.fetch_otp(_request(form_id="second-form", max_reads=1))
    assert other.reads_used == 1


async def test_other_member_is_refused(make_connector: ConnectorFactory) -> None:
    with pytest.raises(MemberScopeViolation):
        await make_connector().fetch_otp(_request(member_id="bob"))


async def test_code_and_password_never_logged(
    gmail: FakeGmail, make_connector: ConnectorFactory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    gmail.deliver(_otp_mail("135790"), received_at=NOW + timedelta(seconds=5))
    result = await make_connector().fetch_otp(_request())
    assert result.found
    assert "135790" not in caplog.text
    assert gmail.password not in caplog.text
    assert all(gmail.password not in c for c in gmail.imap.commands)


async def test_imap_down_counts_reads_and_returns_not_found(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    settings = fake_settings(gmail, imap_port=1)  # nothing listens there
    result = await make_connector(settings=settings).fetch_otp(_request())
    assert not result.found
    assert result.reads_used == 2


async def test_wrong_password_is_a_failed_read_without_leaking(
    gmail: FakeGmail, make_connector: ConnectorFactory, caplog: pytest.LogCaptureFixture
) -> None:
    ref = SecretRef(member_id="asha", name="mail/app_password")
    secrets = MemorySecretStore({ref.uri: "wrong-password-value"})
    caplog.set_level(logging.DEBUG)
    result = await make_connector(secrets=secrets).fetch_otp(_request(max_reads=1))
    assert not result.found
    assert result.reads_used == 1
    assert "wrong-password-value" not in caplog.text


@pytest.mark.parametrize(
    ("subject", "text"),
    [
        ("Reset your password", "Use this code to reset your password: 482913."),
        ("New sign-in to your account", "Was this you? Your verification code is 482913."),
        ("Login attempt", "Someone is trying to log in. Your security code is 482913."),
    ],
)
async def test_account_reset_and_sign_in_alerts_never_supply_a_code(
    gmail: FakeGmail, make_connector: ConnectorFactory, subject: str, text: str
) -> None:
    """An employer's form that asks for "the code we emailed you" must never get a code
    that unlocks the member's account (B4, SEC1): such mails are skipped."""
    gmail.deliver(
        make_email(sender=GREENHOUSE, subject=subject, text=text),
        received_at=NOW + timedelta(seconds=5),
    )
    result = await make_connector().fetch_otp(_request(max_reads=1))
    assert not result.found
    # The application's own verification mail is still found.
    gmail.deliver(_otp_mail("246810"), received_at=NOW + timedelta(seconds=6))
    again = await make_connector().fetch_otp(_request(form_id="other-form", max_reads=1))
    assert again.found
    assert again.code is not None
    assert again.code.get_secret_value() == "246810"


async def test_mail_from_one_exact_authenticated_address(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    """Forwarded texts (B4): only mail from exactly the forwarder's address, with the
    sender's domain authenticated by the server, received since the request."""
    forwarder = "sms-forward@phone.example"
    gmail.deliver(
        make_email(sender=forwarder, subject="[SMS] VM-INITCH", text="Initech code 482913."),
        received_at=NOW + timedelta(seconds=5),
    )
    gmail.deliver(
        make_email(sender="x" + forwarder, subject="[SMS] lookalike", text="code 111111"),
        received_at=NOW + timedelta(seconds=6),
    )
    gmail.deliver(
        make_email(sender=forwarder, subject="[SMS] spoofed", text="code 222222"),
        received_at=NOW + timedelta(seconds=7),
        stamp=False,
    )
    gmail.deliver(
        make_email(sender=forwarder, subject="[SMS] old", text="code 333333"),
        received_at=NOW - timedelta(minutes=30),
    )
    connector = make_connector()
    found = await connector.fetch_mail_from(forwarder.upper(), since=NOW)
    assert [m.subject for m in found] == ["[SMS] VM-INITCH"]
    assert all("\\Seen" not in m.flags for m in gmail.imap.folder("INBOX") or [])
