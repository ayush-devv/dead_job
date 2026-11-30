"""The long-running engine's housekeeping (H10, PV3, PV6): the run window keeps the laptop
awake through a keep-awake hold that the runtime acquires and releases itself, the
daily retention prune of third-party personal data and the expiry of step traces. The keep-awake backend is a fake:
no test starts ``caffeinate`` or touches the OS power settings."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.app.runtime import EngineRuntime
from snoozehire.browser.evidence import EvidenceStore, TraceEntry
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import RunWindow, SnoozeHireConfig
from snoozehire.contracts.driver import FakeDriver
from snoozehire.outreach.models import Contact, ContactSource, MessageStatus, OutreachMessage
from snoozehire.outreach.sql_store import SqlOutreachStore
from snoozehire.server.keepawake import KeepAwake, KeepAwakeController
from snoozehire.store.models import InboxEventRow
from tests.core.conftest import MutableClock
from tests.e2e.conftest import MEMBER, asha_config

pytestmark = pytest.mark.e2e

OVERNIGHT = RunWindow(start=time(23, 0), end=time(6, 0), timezone="Asia/Kolkata")
IN_WINDOW = datetime(2026, 11, 30, 19, 30, tzinfo=UTC)  # 01:00 IST, Tuesday
OUT_OF_WINDOW = datetime(2026, 12, 1, 4, 30, tzinfo=UTC)  # 10:00 IST


@dataclass
class FakeProcess:
    """Stands in for the ``caffeinate`` / ``systemd-inhibit`` helper."""

    running: bool = True
    terminated: int = 0

    def poll(self) -> int | None:
        return None if self.running else 0

    def terminate(self) -> None:
        self.terminated += 1
        self.running = False

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0


@dataclass
class FakeBackend:
    """A keep-awake backend that records every hold it hands out."""

    holds: list[KeepAwake] = field(default_factory=list[KeepAwake])

    def __call__(self, reason: str) -> KeepAwake:
        hold = KeepAwake("fake", True, reason, _process=FakeProcess())
        self.holds.append(hold)
        return hold

    @property
    def active(self) -> list[KeepAwake]:
        return [h for h in self.holds if h.active]


@dataclass
class Setup:
    engine: Engine
    runtime: EngineRuntime
    backend: FakeBackend
    clock: MutableClock
    members: list[str]


@pytest.fixture
async def setup(tmp_path: Path) -> AsyncIterator[Setup]:
    clock = MutableClock(IN_WINDOW)
    configs = StaticConfigProvider([asha_config(run_window=OVERNIGHT)])
    engine = build_engine(
        EngineSettings(data_dir=tmp_path), configs=configs, driver=FakeDriver(), clock=clock
    )
    await engine.prepare(migrate=False)
    members = [MEMBER, "ghost"]  # "ghost" has no config: maintenance must skip it

    async def lister() -> list[str]:
        return list(members)

    backend = FakeBackend()
    runtime = EngineRuntime(
        engine,
        members=lister,
        keep_awake=KeepAwakeController(backend),
        maintenance_interval_s=0.01,
    )
    try:
        yield Setup(engine, runtime, backend, clock, members)
    finally:
        await runtime.stop_maintenance()
        await engine.close()


async def test_the_window_holds_the_machine_awake_and_lets_it_sleep_after(setup: Setup) -> None:
    maintenance = setup.runtime.maintenance
    report = await maintenance.tick()
    assert report.awake is True
    assert len(setup.backend.holds) == 1
    assert setup.backend.holds[0].detail == "SnoozeHire run window"
    assert (await maintenance.tick()).awake is True
    assert len(setup.backend.holds) == 1  # one hold for the whole window, not per tick

    setup.clock.now = OUT_OF_WINDOW
    assert (await maintenance.tick()).awake is False
    assert setup.backend.active == []

    setup.clock.now = IN_WINDOW + timedelta(days=1)
    assert (await maintenance.tick()).awake is True
    assert len(setup.backend.active) == 1
    await setup.runtime.stop_maintenance()  # shutdown releases the hold
    assert setup.backend.active == []


async def test_keep_awake_false_never_holds(tmp_path: Path) -> None:
    window = OVERNIGHT.model_copy(update={"keep_awake": False})
    configs = StaticConfigProvider([asha_config(run_window=window)])
    engine = build_engine(
        EngineSettings(data_dir=tmp_path),
        configs=configs,
        driver=FakeDriver(),
        clock=MutableClock(IN_WINDOW),
    )
    backend = FakeBackend()

    async def lister() -> list[str]:
        return [MEMBER]

    runtime = EngineRuntime(engine, members=lister, keep_awake=KeepAwakeController(backend))
    try:
        assert await runtime.maintenance.refresh_keep_awake() is False
        assert backend.holds == []
    finally:
        await engine.close()


async def test_the_runtime_timer_acquires_and_stop_releases(setup: Setup) -> None:
    """The timer the runtime starts with ``start()`` does the same on its own."""
    setup.runtime.start_maintenance()
    for _ in range(200):
        if setup.backend.active:
            break
        await asyncio.sleep(0.01)
    assert len(setup.backend.active) == 1
    setup.clock.now = OUT_OF_WINDOW
    for _ in range(200):
        if not setup.backend.active:
            break
        await asyncio.sleep(0.01)
    assert setup.backend.active == []
    setup.clock.now = IN_WINDOW
    for _ in range(200):
        if setup.backend.active:
            break
        await asyncio.sleep(0.01)
    await setup.runtime.stop_maintenance()
    assert setup.backend.active == []


async def test_old_third_party_data_is_pruned_once_a_day(setup: Setup) -> None:
    """PV3: an inbox event past ``privacy.third_party_retention_days`` (180) goes on
    the first tick; a second tick the same day does not prune again."""
    async with setup.engine.db.transaction() as session:
        session.add(
            InboxEventRow(
                id="inbox-old",
                member_id=MEMBER,
                channel="linkedin",
                external_id="thread-1:msg-1",
                received_at=IN_WINDOW - timedelta(days=200),
                data={},
                created_at=IN_WINDOW - timedelta(days=200),
            )
        )
    first = await setup.runtime.maintenance.tick()
    assert first.pruned == {MEMBER: 1}
    second = await setup.runtime.maintenance.tick()
    assert second.pruned == {}
    setup.clock.advance(days=1)
    assert (await setup.runtime.maintenance.tick()).pruned == {MEMBER: 0}


async def test_build_engine_feeds_apply_outcomes_to_the_auto_pause(tmp_path: Path) -> None:
    """R4/H7 wiring: the composition root hands its AutoPause to the job workflow."""
    engine = build_engine(
        EngineSettings(data_dir=tmp_path),
        configs=StaticConfigProvider([SnoozeHireConfig(member_id=MEMBER)]),
        driver=FakeDriver(),
    )
    try:
        assert engine.services.adapter_health is engine.auto_pause
    finally:
        await engine.close()


async def test_the_outreach_store_behind_send_email_is_pruned(setup: Setup) -> None:
    """PV3: the contacts and messages behind the ``send_email`` tool are pruned with
    the other third-party rows; a contact mailed recently stays."""
    store = setup.engine.send_email.outreach_store
    assert isinstance(store, SqlOutreachStore)
    old = IN_WINDOW - timedelta(days=200)
    stale = Contact.create(
        member_id=MEMBER, email="riya@example.com", company="Globex Labs", source=ContactSource.POST
    ).model_copy(update={"created_at": old, "updated_at": old})
    active = Contact.create(
        member_id=MEMBER, email="sam@example.com", company="Initech", source=ContactSource.POST
    ).model_copy(update={"created_at": old, "updated_at": old})
    await store.save_contact(stale)
    await store.save_contact(active)
    for n, (contact, at) in enumerate(((stale, old), (active, IN_WINDOW - timedelta(days=3)))):
        await store.save_message(
            OutreachMessage(
                member_id=MEMBER,
                contact_id=contact.id,
                campaign="default",
                sequence=0,
                idempotency_key=f"key-{n}",
                message_id=f"<m{n}@snoozehire.example>",
                to=contact.email,
                subject="Backend Engineer II",
                body_text="Hello",
                status=MessageStatus.SENT,
                created_at=at,
                sent_at=at,
            )
        )
    report = await setup.runtime.maintenance.tick()
    assert report.pruned == {MEMBER: 2}  # the old message and the stale contact
    assert await store.get_contact(MEMBER, stale.id) is None
    assert await store.get_contact(MEMBER, active.id) is not None
    assert await store.get_message(MEMBER, "key-0") is None
    assert await store.get_message(MEMBER, "key-1") is not None


async def test_a_closed_controller_never_acquires_again(setup: Setup) -> None:
    """Shutdown race: an update still running when the runtime stops must not leave a
    helper process (``systemd-inhibit`` does not exit with the engine)."""
    await setup.runtime.stop_maintenance()
    assert await setup.runtime.maintenance.refresh_keep_awake() is False
    assert setup.backend.holds == []


def _age(path: Path, at: datetime) -> Path:
    """Give ``path`` the modification time ``at`` (prune_evidence ages files by mtime)."""
    os.utime(path, (at.timestamp(), at.timestamp()))
    return path


async def test_expired_step_traces_are_pruned_by_the_daily_maintenance(setup: Setup) -> None:
    """PV6: the runtime's own daily pass deletes step traces older than
    ``evidence.trace_retention_days`` (30) under the engine's evidence folder; fresh
    traces, screenshots, saved pages and confirmations stay. No manual
    ``snoozehire browser prune-evidence`` is needed."""
    now = setup.clock()
    root = setup.engine.settings.evidence_root
    evidence = EvidenceStore(root, MEMBER, "opp-1", clock=setup.clock)
    entry = [TraceEntry(at=now.isoformat(), action="click", target="css=#next")]
    old_trace = _age(Path(evidence.write_trace(entry, "apply").path), now - timedelta(days=31))
    fresh_trace = _age(Path(evidence.write_trace(entry, "apply").path), now - timedelta(days=29))
    old_shot = _age(
        Path(evidence.write_screenshot(b"png", "confirmation").path), now - timedelta(days=400)
    )
    old_page = _age(
        Path(evidence.write_page("<html></html>", "confirmation").path), now - timedelta(days=400)
    )
    other = EvidenceStore(root, "bob", "opp-9", clock=setup.clock)
    bobs_trace = _age(Path(other.write_trace(entry, "apply").path), now - timedelta(days=90))

    report = await setup.runtime.maintenance.tick()

    assert report.traces == {MEMBER: 1}
    assert not old_trace.exists()
    assert fresh_trace.exists()
    assert old_shot.exists()
    assert old_page.exists()
    assert bobs_trace.exists()  # bob is not an active member here: only asha's folder
    # Once a day: a second tick the same day does not walk the folder again ...
    assert (await setup.runtime.maintenance.tick()).traces == {}
    # ... and the next day the trace that has aged past 30 days goes too.
    setup.clock.advance(days=2)
    assert (await setup.runtime.maintenance.tick()).traces == {MEMBER: 1}
    assert not fresh_trace.exists()
    assert old_shot.exists()


async def test_the_trace_retention_follows_the_members_config(tmp_path: Path) -> None:
    """``evidence.trace_retention_days`` is the member's own setting (PV6)."""
    clock = MutableClock(IN_WINDOW)
    config = asha_config(evidence={"trace_retention_days": 7})
    engine = build_engine(
        EngineSettings(data_dir=tmp_path),
        configs=StaticConfigProvider([config]),
        driver=FakeDriver(),
        clock=clock,
    )
    await engine.prepare(migrate=False)

    async def lister() -> list[str]:
        return [MEMBER]

    runtime = EngineRuntime(engine, members=lister)
    try:
        evidence = EvidenceStore(engine.settings.evidence_root, MEMBER, "opp-1", clock=clock)
        entry = [TraceEntry(at=IN_WINDOW.isoformat(), action="click")]
        week_old = _age(
            Path(evidence.write_trace(entry, "apply").path), IN_WINDOW - timedelta(days=8)
        )
        report = await runtime.maintenance.tick()
        assert report.traces == {MEMBER: 1}
        assert not week_old.exists()
    finally:
        await runtime.stop_maintenance()
        await engine.close()
