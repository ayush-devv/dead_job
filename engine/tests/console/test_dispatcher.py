"""The notification dispatcher: console first, dedupe, kill switch, daily cap, isolation of
channel failures, audit (E6, H7, X3)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.connectors import (
    Notification,
    NotificationKind,
    NotifyResult,
    Priority,
)
from snoozehire.notify.dispatcher import SAFETY_KINDS, NotificationDispatcher
from snoozehire.notify.log import CONSOLE_CHANNEL, InMemoryNotificationLog
from tests.contracts.fakes import InMemoryAuditSink, InMemoryKillSwitch


class RecordingChannel:
    """A notifier that records, fails on demand or raises."""

    def __init__(self, name: str = "phone", *, deliver: bool = True, explode: bool = False) -> None:
        self._name = name
        self.deliver = deliver
        self.explode = explode
        self.seen: list[Notification] = []

    @property
    def name(self) -> str:
        return self._name

    async def notify(self, notification: Notification) -> NotifyResult:
        if self.explode:
            msg = "token=SHOULD-NOT-LEAK"
            raise RuntimeError(msg)
        self.seen.append(notification)
        return NotifyResult(channel="wrong-name", delivered=self.deliver, detail="ok")


class Clock:
    def __init__(self) -> None:
        self.now = utc_now()

    def __call__(self) -> datetime:
        return self.now


def _note(kind: NotificationKind = NotificationKind.OFFER, key: str | None = None) -> Notification:
    return Notification(
        member_id="asha",
        kind=kind,
        priority=Priority.HIGH,
        title="Offer from Acme Testbed",
        dedupe_key=key,
    )


def _dispatcher(
    *channels: RecordingChannel, cap: int = 30, clock: Clock | None = None
) -> tuple[NotificationDispatcher, InMemoryNotificationLog, InMemoryKillSwitch, InMemoryAuditSink]:
    log = InMemoryNotificationLog()
    kill = InMemoryKillSwitch()
    audit = InMemoryAuditSink()
    dispatcher = NotificationDispatcher(
        log=log,
        kill_switch=kill,
        audit=audit,
        channels=channels,
        max_per_channel_per_day=cap,
        clock=clock or Clock(),
    )
    return dispatcher, log, kill, audit


async def test_console_first_then_channels() -> None:
    phone = RecordingChannel()
    dispatcher, log, _, audit = _dispatcher(phone)
    results = await dispatcher.notify(_note())
    assert [r.channel for r in results] == [CONSOLE_CHANNEL, "phone"]
    assert all(r.delivered for r in results)
    assert len(phone.seen) == 1
    assert {r.channel for r in await log.recent("asha")} == {"phone", CONSOLE_CHANNEL}
    assert audit.events[-1].action == "notify.send"
    assert audit.events[-1].outcome == "delivered"
    assert dispatcher.channel_names == ("phone",)


async def test_dedupe_key_is_sent_once_per_channel() -> None:
    phone = RecordingChannel()
    dispatcher, log, _, _ = _dispatcher(phone)
    await dispatcher.notify(_note(key="offer:opp-1"))
    second = await dispatcher.notify(_note(key="offer:opp-1"))
    assert [r.detail for r in second] == ["duplicate", "duplicate"]
    assert len(phone.seen) == 1
    assert len(await log.recent("asha", channel=CONSOLE_CHANNEL)) == 1


async def test_undelivered_attempt_does_not_block_a_retry() -> None:
    phone = RecordingChannel(deliver=False)
    dispatcher, _, _, _ = _dispatcher(phone)
    await dispatcher.notify(_note(key="k"))
    phone.deliver = True
    results = await dispatcher.notify(_note(key="k"))
    assert results[1].delivered
    assert len(phone.seen) == 2


async def test_kill_switch_holds_back_everything_but_safety_alerts() -> None:
    phone = RecordingChannel()
    dispatcher, log, kill, _ = _dispatcher(phone)
    await kill.engage(member_id="asha", reason="test", actor="member:asha")
    results = await dispatcher.notify(_note(NotificationKind.OFFER))
    assert results[0].delivered  # the console always gets it
    assert results[1].detail == "kill_switch"
    assert phone.seen == []
    for kind in SAFETY_KINDS:
        assert (await dispatcher.notify(_note(kind)))[1].delivered
    assert len(phone.seen) == len(SAFETY_KINDS)
    assert len(await log.recent("asha", channel=CONSOLE_CHANNEL)) == 1 + len(SAFETY_KINDS)


async def test_daily_cap_is_rolling_24h() -> None:
    clock = Clock()
    phone = RecordingChannel()
    dispatcher, _, _, _ = _dispatcher(phone, cap=2, clock=clock)
    for _ in range(2):
        assert (await dispatcher.notify(_note()))[1].delivered
    capped = await dispatcher.notify(_note())
    assert capped[0].delivered
    assert capped[1].detail == "daily_cap"
    clock.now += timedelta(hours=24, seconds=1)
    assert (await dispatcher.notify(_note()))[1].delivered


async def test_a_broken_channel_does_not_stop_the_others() -> None:
    broken = RecordingChannel("broken", explode=True)
    phone = RecordingChannel("phone")
    dispatcher, log, _, audit = _dispatcher(broken, phone)
    results = await dispatcher.notify(_note())
    assert results[1].detail == "error:RuntimeError"
    assert results[2].delivered
    assert "SHOULD-NOT-LEAK" not in str([r.model_dump() for r in results])
    assert all("SHOULD-NOT-LEAK" not in e.model_dump_json() for e in audit.events)
    records = await log.recent("asha", channel="broken")
    assert records
    assert not records[0].delivered


async def test_channel_names_must_be_unique() -> None:
    with pytest.raises(ValueError, match="unique"):
        _dispatcher(RecordingChannel("a"), RecordingChannel("a"))
    with pytest.raises(ValueError, match="unique"):
        _dispatcher(RecordingChannel(CONSOLE_CHANNEL))
    with pytest.raises(ValueError, match="at least 1"):
        _dispatcher(cap=0)


async def test_log_is_member_scoped_and_dismissable() -> None:
    dispatcher, log, _, _ = _dispatcher()
    await dispatcher.notify(_note())
    await dispatcher.notify(Notification(member_id="bo", kind=NotificationKind.OFFER, title="Bo"))
    asha = await log.recent("asha")
    assert len(asha) == 1
    assert asha[0].member_id == "asha"
    assert not await log.dismiss("bo", asha[0].id)
    assert await log.dismiss("asha", asha[0].id)
    assert await log.recent("asha") == []
    assert len(await log.recent("bo")) == 1
