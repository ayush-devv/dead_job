"""Waiting for a texted code (B4, H7) and the Android forwarded-text reader."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from snoozehire.contracts.connectors import MailMessage
from snoozehire.contracts.errors import KillSwitchEngaged, SecretUnavailable
from snoozehire.phone.codes import TextMessage
from snoozehire.phone.forwarded import ForwardedTextReader
from snoozehire.phone.source import TextCodeRequest, TextCodes, TextsUnavailable

ASKED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = ASKED
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


class ScriptedReader:
    """Texts that "arrive" at given times; or a reader that cannot read at all."""

    def __init__(
        self, clock: Clock, arrivals: list[tuple[int, str]], *, broken: str | None = None
    ) -> None:
        self._clock = clock
        self._arrivals = arrivals
        self._broken = broken
        self.reads = 0

    @property
    def name(self) -> str:
        return "scripted"

    @property
    def poll_seconds(self) -> float:
        return 5.0

    async def texts_since(self, since: datetime) -> list[TextMessage]:
        self.reads += 1
        if self._broken:
            raise TextsUnavailable(self._broken)
        now = self._clock.now
        return [
            TextMessage(ASKED + timedelta(seconds=s), body, "VM-INITCH")
            for s, body in self._arrivals
            if ASKED + timedelta(seconds=s) <= now and ASKED + timedelta(seconds=s) >= since
        ]


def _request(clock: Clock, seconds: int = 120) -> TextCodeRequest:
    return TextCodeRequest(
        requested_at=ASKED,
        deadline=clock.now + timedelta(seconds=seconds),
        site_words=("initech",),
    )


def test_waits_until_the_code_arrives() -> None:
    clock = Clock()
    reader = ScriptedReader(clock, [(22, "Your Initech code is 482913.")])
    codes = TextCodes([reader], clock=clock, sleep=clock.sleep)
    result = asyncio.run(codes.fetch(_request(clock)))
    assert result.code is not None
    assert result.code.get_secret_value() == "482913"
    assert clock.now - ASKED < timedelta(seconds=30)  # polled every 5 s, not a long wait


def test_gives_up_at_the_deadline() -> None:
    clock = Clock()
    reader = ScriptedReader(clock, [(500, "Your Initech code is 482913.")])
    result = asyncio.run(TextCodes([reader], clock=clock, sleep=clock.sleep).fetch(_request(clock)))
    assert result.code is None
    assert clock.now <= ASKED + timedelta(seconds=126)


def test_stops_at_once_when_every_reader_is_unavailable() -> None:
    clock = Clock()
    reader = ScriptedReader(clock, [], broken="no Full Disk Access")
    result = asyncio.run(TextCodes([reader], clock=clock, sleep=clock.sleep).fetch(_request(clock)))
    assert result.code is None
    assert result.unavailable == ("scripted: no Full Disk Access",)
    assert clock.slept == []


def test_one_broken_reader_does_not_stop_the_other() -> None:
    clock = Clock()
    broken = ScriptedReader(clock, [], broken="no access")
    working = ScriptedReader(clock, [(12, "Initech: 554433 is your OTP.")])
    codes = TextCodes([broken, working], clock=clock, sleep=clock.sleep)
    result = asyncio.run(codes.fetch(_request(clock)))
    assert result.code is not None
    assert result.code.get_secret_value() == "554433"
    assert broken.reads == 1


def test_the_kill_switch_stops_the_wait() -> None:
    clock = Clock()
    reader = ScriptedReader(clock, [(500, "Your Initech code is 482913.")])
    checks = 0

    async def still_running() -> None:
        nonlocal checks
        checks += 1
        if checks == 3:
            raise KillSwitchEngaged("stopped")

    codes = TextCodes([reader], clock=clock, sleep=clock.sleep)
    with pytest.raises(KillSwitchEngaged):
        asyncio.run(codes.fetch(_request(clock), still_running=still_running))
    assert reader.reads == 2


def test_at_least_one_reader() -> None:
    with pytest.raises(ValueError, match="at least one"):
        TextCodes([], clock=Clock(), sleep=Clock().sleep)


# --------------------------------------------------------------------------- Android


def _mail(subject: str, text: str, *, at: datetime = ASKED) -> MailMessage:
    return MailMessage(
        message_id=f"<{subject}@example.com>",
        from_address="asha.test@example.com",
        subject=subject,
        received_at=at,
        text=text,
    )


class FakeMailbox:
    def __init__(self, messages: list[MailMessage], *, fail: bool = False) -> None:
        self.messages = messages
        self.fail = fail
        self.asked: list[str] = []

    async def fetch_mail_from(self, address: str, *, since: datetime) -> list[MailMessage]:
        self.asked.append(address)
        if self.fail:
            raise SecretUnavailable("no app password")
        return [m for m in self.messages if m.received_at >= since]


def test_forwarded_texts_need_the_subject_word_and_never_our_own_alerts() -> None:
    mailbox = FakeMailbox(
        [
            _mail("[SMS] from VM-INITCH", "Your Initech code is 482913."),
            _mail("Dinner?", "Your Initech code is 111111."),
            _mail("[SnoozeHire] [SMS] alert", "Your Initech code is 222222."),
        ]
    )
    reader = ForwardedTextReader(mailbox, sender="Asha.Test@example.com", marker="[sms]")
    texts = asyncio.run(reader.texts_since(ASKED - timedelta(seconds=30)))
    assert [t.text for t in texts] == ["[SMS] from VM-INITCH\nYour Initech code is 482913."]
    assert mailbox.asked == ["asha.test@example.com"]


def test_a_mailbox_that_cannot_be_read_is_unavailable() -> None:
    reader = ForwardedTextReader(FakeMailbox([], fail=True), sender="a@example.com", marker="[SMS]")
    with pytest.raises(TextsUnavailable):
        asyncio.run(reader.texts_since(ASKED))


def test_a_subject_word_is_required() -> None:
    with pytest.raises(ValueError, match="subject word"):
        ForwardedTextReader(FakeMailbox([]), sender="a@example.com", marker=" ")
