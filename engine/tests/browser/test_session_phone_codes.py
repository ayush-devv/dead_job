"""``fill_otp`` with a texted code or an authenticator-app code (B4, B5, SEC1).

The code goes from the reader (or the vault key) straight into the field: it is never
returned, traced or kept in evidence, and a page that asks for another kind of code is
refused before a read is charged."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta

import pytest
from pydantic import SecretStr

from snoozehire.contracts.connectors import PortalAccount, SecretRef
from snoozehire.contracts.tools import EvidenceKind, FillOtpInput, FillOtpStatus, OtpChannel
from snoozehire.phone.codes import TextMessage
from snoozehire.phone.source import TextCodes
from snoozehire.vault.totp import dumps, parse_setup_key, totp
from tests.browser.conftest import Harness
from tests.browser.helpers import MEMBER, fixed_clock

pytestmark = pytest.mark.slow

SMS_CODE = "482913"
SETUP_KEY = base64.b32encode(b"12345678901234567890").decode()


class _Clock:
    """Moves on while the text reader waits, so a missing code ends at the deadline."""

    def __init__(self) -> None:
        self.now = fixed_clock()

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class _Texts:
    def __init__(self, *bodies: str) -> None:
        self.bodies = bodies
        self.reads = 0

    @property
    def name(self) -> str:
        return "test texts"

    @property
    def poll_seconds(self) -> float:
        return 5.0

    async def texts_since(self, since: datetime) -> list[TextMessage]:
        del since
        self.reads += 1
        at = fixed_clock() + timedelta(seconds=10)
        return [TextMessage(at, body, "VM-ACMECO") for body in self.bodies]


def _texts(*bodies: str) -> tuple[TextCodes, _Texts]:
    reader = _Texts(*bodies)
    clock = _Clock()
    return TextCodes([reader], clock=clock, sleep=clock.sleep), reader


class _Accounts:
    """Finds accounts; making one would be a bug (``account_for`` is never called)."""

    def __init__(self, accounts: list[PortalAccount]) -> None:
        self.accounts = accounts
        self.created: list[str] = []

    async def find(self, member_id: str, host: str) -> PortalAccount | None:
        return next((a for a in self.accounts if a.member_id == member_id and a.host == host), None)

    async def account_for(self, member_id: str, host: str) -> PortalAccount | None:
        self.created.append(host)
        return None


async def _with_authenticator(harness: Harness) -> _Accounts:
    password = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(password, SecretStr("Asha-Portal-Pa55!"))
    key = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/totp")
    await harness.secrets.put(key, SecretStr(dumps(parse_setup_key(SETUP_KEY))))
    account = PortalAccount(
        member_id=MEMBER, host="127.0.0.1", email="asha.test@example.com", password_ref=password
    )
    return _Accounts([account])


async def test_a_texted_code_is_typed_and_never_returned(harness: Harness) -> None:
    texts, reader = _texts(f"Your Acme verification code is {SMS_CODE}.")
    session = await harness.open(
        "pages/sms_code.html", deps=harness.deps(texts=texts), company="Acme"
    )
    out = await session.fill_otp(FillOtpInput(target="css=#code", channel=OtpChannel.SMS))
    assert out.status is FillOtpStatus.FILLED, out.detail
    assert out.reads_used == 1
    assert SMS_CODE not in out.model_dump_json()
    assert await session.page.input_value("#code") == SMS_CODE
    assert harness.mail.requests == []  # the mailbox is not read for a texted code
    assert reader.reads == 1
    shot = await session.save_evidence(EvidenceKind.PAGE_HTML, "after-sms")
    trace = await session.save_evidence(EvidenceKind.STEP_TRACE, "trace")
    for ref in (shot, trace):
        assert SMS_CODE not in _stored(ref.path)
    assert all(SMS_CODE not in repr(e) for e in session.trace)


async def test_another_accounts_code_is_never_typed(harness: Harness) -> None:
    texts, _ = _texts("Asha, here's your PIN 368457", "Your OtherCo code is 111222.")
    session = await harness.open(
        "pages/sms_code.html", deps=harness.deps(texts=texts), company="Acme"
    )
    out = await session.fill_otp(FillOtpInput(target="css=#code", channel=OtpChannel.SMS))
    assert out.status is FillOtpStatus.NOT_FOUND
    assert await session.page.input_value("#code") == ""


async def test_the_wrong_channel_is_refused_before_a_read(harness: Harness) -> None:
    texts, reader = _texts(f"Your Acme code is {SMS_CODE}.")
    session = await harness.open("pages/otp.html", deps=harness.deps(texts=texts), company="Acme")
    out = await session.fill_otp(FillOtpInput(target="css=#code", channel=OtpChannel.SMS))
    assert out.status is FillOtpStatus.REFUSED
    assert "channel email" in out.detail
    assert out.reads_used == 0
    assert reader.reads == 0
    sms = await harness.open(
        "pages/sms_code.html", deps=harness.deps(texts=texts), company="Acme", opportunity_id="o2"
    )
    out = await sms.fill_otp(FillOtpInput(target="css=#code", channel=OtpChannel.AUTHENTICATOR))
    assert out.status is FillOtpStatus.REFUSED
    assert "channel sms" in out.detail


async def test_without_a_phone_reader_the_sms_channel_refuses(harness: Harness) -> None:
    session = await harness.open("pages/sms_code.html", company="Acme")
    out = await session.fill_otp(FillOtpInput(target="css=#code", channel=OtpChannel.SMS))
    assert out.status is FillOtpStatus.REFUSED
    assert "Phone codes" in out.detail
    assert out.reads_used == 0


async def test_an_authenticator_code_from_the_accounts_key(harness: Harness) -> None:
    accounts = await _with_authenticator(harness)
    session = await harness.open("pages/authenticator.html", deps=harness.deps(accounts=accounts))
    out = await session.fill_otp(FillOtpInput(target="css=#code", channel=OtpChannel.AUTHENTICATOR))
    assert out.status is FillOtpStatus.FILLED, out.detail
    expected = totp(parse_setup_key(SETUP_KEY), fixed_clock())
    assert await session.page.input_value("#code") == expected
    assert expected not in out.model_dump_json()
    assert all(expected not in repr(e) for e in session.trace)
    assert accounts.created == []


async def test_no_key_no_authenticator_code_and_no_account_is_made(harness: Harness) -> None:
    accounts = _Accounts([])
    session = await harness.open("pages/authenticator.html", deps=harness.deps(accounts=accounts))
    out = await session.fill_otp(FillOtpInput(target="css=#code", channel=OtpChannel.AUTHENTICATOR))
    assert out.status is FillOtpStatus.REFUSED
    assert "authenticator key" in out.detail
    assert out.reads_used == 0
    assert accounts.created == []
    assert await session.page.input_value("#code") == ""


def test_sms_and_authenticator_give_codes_only() -> None:
    with pytest.raises(ValueError, match="only an e-mail can carry a link"):
        FillOtpInput.model_validate({"kind": "link", "channel": "sms"})


def _stored(path: str) -> str:
    import gzip
    from pathlib import Path

    raw = Path(path).read_bytes()
    return gzip.decompress(raw).decode() if path.endswith(".gz") else raw.decode()
