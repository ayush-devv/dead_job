"""Notifications leave the engine in production (E6, E7, H7, ADR-0008).

Through ``build_console`` (what ``console serve`` runs):

* with the server's ``whatsapp.yaml`` an engine auto-pause reaches the member's phone
  as a template message (a local fake of the Cloud API), and a signed ``stop`` from
  their registered number engages the kill switch through the webhook app;
* ``console serve --server`` serves that webhook as its own app on its own port and
  never mounts it on the console;
* console alerts, their dismissals and the dedupe state survive a restart;
* the Google Sheets sync is wired (off until the member enables it), and the runtime's
  maintenance timer keeps an enabled member's sheet in step every hour, never while the
  kill switch is engaged;
* a parked job's alert from the job workflow (``JobServices.notifier``) reaches the
  console log;
* the daily digest goes out from the runtime's maintenance timer, once a day.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select
from testbed.catalog import job_posting
from typer.testing import CliRunner

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.app.console import ConsoleEngine, FileConfigStore, build_console, email_channel
from snoozehire.app.maintenance import RuntimeMaintenance
from snoozehire.app.notifications import WHATSAPP_CONFIG_ENV, DigestSender, SheetSyncer
from snoozehire.config import FileConfigProvider, StaticConfigProvider
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.console import cli as console_cli
from snoozehire.console import wiring
from snoozehire.console.memory import InMemoryConfigStore
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.connectors import (
    SERVER_SECRETS_OWNER,
    Notification,
    NotificationKind,
    Priority,
    SecretRef,
)
from snoozehire.contracts.driver import FakeDriver
from snoozehire.contracts.jobs import ApplyRoute, ApplyRouteKind, LifecycleState, ParkReason
from snoozehire.contracts.policy import PauseReason
from snoozehire.notify.email_digest import EmailNotifier, InMemoryDigestQueue
from snoozehire.notify.log import CONSOLE_CHANNEL
from snoozehire.notify.sheets import WORKSHEET_TITLE, GoogleSheetsSync, SheetsBackend
from snoozehire.notify.whatsapp_webhook import WEBHOOK_PATH, create_webhook_app, sign_body
from snoozehire.spine.workflow import JobRunStatus
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from snoozehire.store.models import IdempotencyKeyRow
from tests.console.fakes import FakeMailConnector, FakeSheetsBackend
from tests.console.graph_fake import ACCESS_TOKEN, GraphFake, serve_on_localhost
from tests.core.conftest import MutableClock
from tests.e2e.conftest import MEMBER, asha_config, no_sleep
from tests.mail.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

SECRET = "s" * 40
TOKEN = "t" * 32
PHONE_ID = "100000000000002"
APP_SECRET = "app-secret-for-tests"
ASHA_NUMBER = "15550100123"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "console"


async def _migrated(data_dir: Path) -> None:
    await asyncio.to_thread(data_dir.mkdir, parents=True, exist_ok=True)
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    await upgrade(db)
    await db.dispose()


def _laptop(data_dir: Path) -> ConsoleSettings:
    return ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr(SECRET),
        laptop_token=SecretStr(TOKEN),
        laptop_member_id=MEMBER,
    )


def _server_secret(name: str) -> SecretRef:
    return SecretRef(member_id=SERVER_SECRETS_OWNER, name=name)


def _stop_from(sender: str) -> bytes:
    """A WhatsApp Cloud API text-message webhook body saying ``stop``."""
    raw = (FIXTURES / "whatsapp_text_message.json").read_text(encoding="utf-8")
    data = json.loads(raw.replace("__TIMESTAMP__", str(int(time.time()))))
    value = data["entry"][0]["changes"][0]["value"]
    value["metadata"]["phone_number_id"] = PHONE_ID
    message = value["messages"][0]
    message.update({"from": sender, "id": "wamid.IN.1", "type": "text", "text": {"body": "stop"}})
    return json.dumps(data).encode("utf-8")


@pytest.fixture(autouse=True)
def _no_stray_server_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the files each test writes into its data directory count."""
    monkeypatch.delenv("SNOOZEHIRE_SERVER_CONFIG", raising=False)
    monkeypatch.delenv(WHATSAPP_CONFIG_ENV, raising=False)


@pytest.fixture
def graph() -> Iterator[tuple[GraphFake, str]]:
    """A local fake of the WhatsApp Cloud API on 127.0.0.1."""
    fake = GraphFake()
    with serve_on_localhost(fake.app) as base_url:
        yield fake, base_url


async def _whatsapp_console(data_dir: Path, base_url: str) -> ConsoleEngine:
    """A server-mode console with Asha as a member and WhatsApp set up by the admin."""
    await _migrated(data_dir)
    (data_dir / "server.yaml").write_text(
        "members:\n- {id: asha, display_name: Asha Test, tailscale_login: asha@example.com}\n",
        "utf-8",
    )
    (data_dir / "whatsapp.yaml").write_text(
        f'enabled: true\nphone_number_id: "{PHONE_ID}"\napi_base: "{base_url}"\n', "utf-8"
    )
    vault = MemorySecretStore()
    await vault.put(_server_secret("whatsapp/access_token"), SecretStr(ACCESS_TOKEN))
    await vault.put(_server_secret("whatsapp/app_secret"), SecretStr(APP_SECRET))
    await vault.put(_server_secret("whatsapp/verify_token"), SecretStr("verify-token"))
    settings = ConsoleSettings(
        mode=RunMode.SERVER, data_dir=data_dir, session_secret=SecretStr(SECRET)
    )
    console = build_console(settings, secrets=vault)
    await console.deps.configs.save(asha_config(notify={"whatsapp_number": f"+{ASHA_NUMBER}"}))
    return console


# --------------------------------------------------------------------------- WhatsApp


async def test_whatsapp_alerts_and_commands_through_the_console_wiring(
    tmp_path: Path, graph: tuple[GraphFake, str]
) -> None:
    fake, base_url = graph
    console = await _whatsapp_console(tmp_path / "data", base_url)
    try:
        deps = console.deps
        assert deps.dispatcher is not None
        assert deps.dispatcher.channel_names == ("email", "whatsapp")

        # H7: an engine auto-pause (S7 LinkedIn warning) reaches the member's phone.
        await console.engine.policy.pause(MEMBER, None, PauseReason.LINKEDIN_WARNING, "e2e")
        [alert] = fake.requests
        assert alert["to"] == ASHA_NUMBER
        assert alert["type"] == "template"
        delivered = {
            r.channel: r.delivered
            for r in await deps.notifications.recent(MEMBER)
            if r.notification.kind is NotificationKind.PAUSED
        }
        assert delivered == {"console": True, "email": False, "whatsapp": True}

        # The webhook app: a signed "stop" from the registered number engages the switch.
        assert deps.whatsapp_webhook is not None
        app = create_webhook_app(deps.whatsapp_webhook)
        body = _stop_from(ASHA_NUMBER)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://hook.test") as client:
            unsigned = await client.post(WEBHOOK_PATH, content=body)
            assert unsigned.status_code == 401
            assert not await console.engine.policy.kill_switch.is_engaged(MEMBER)
            signed = await client.post(
                WEBHOOK_PATH,
                content=body,
                headers={"X-Hub-Signature-256": sign_body(APP_SECRET.encode(), body)},
            )
        assert signed.status_code == 200, signed.text
        assert await console.engine.policy.kill_switch.is_engaged(MEMBER)
    finally:
        await console.engine.close()


async def test_console_serve_runs_the_webhook_on_its_own_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graph: tuple[GraphFake, str]
) -> None:
    _, base_url = graph
    data_dir = tmp_path / "data"
    console = await _whatsapp_console(data_dir, base_url)
    served: list[tuple[FastAPI, int]] = []

    def capture(apps: list[tuple[FastAPI, int]], *, host: str) -> None:
        assert host == "127.0.0.1"
        served.extend(apps)

    monkeypatch.setattr(console_cli, "serve_apps", capture)
    wiring.set_deps_factory(lambda settings: console.deps)
    try:
        result = CliRunner().invoke(
            console_cli.app,
            ["serve", "--server", "--data-dir", str(data_dir), "--webhook-port", "8799"],
        )
        assert result.exit_code == 0, result.output
        [(console_app, console_port), (hook_app, hook_port)] = served
        assert (console_port, hook_port) == (8765, 8799)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=console_app, client=("127.0.0.1", 50000)),
            base_url="https://snoozehire.example.ts.net",
        ) as client:
            # ADR-0008: the console never serves the webhook path...
            assert (await client.post(WEBHOOK_PATH, content=b"{}")).status_code == 404
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hook_app), base_url="https://hook.test"
        ) as client:
            # ...and the Funnel-facing app serves nothing but it.
            assert (await client.get("/sheet")).status_code == 404
            assert (await client.post(WEBHOOK_PATH, content=b"{}")).status_code == 401
    finally:
        wiring.set_deps_factory(None)
        await console.engine.close()


# --------------------------------------------------------------------------- log + sheets


_ONCE = Notification(member_id=MEMBER, kind=NotificationKind.OTHER, title="once", dedupe_key="k-1")


async def test_console_alerts_survive_a_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    first = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    try:
        await first.engine.policy.pause(MEMBER, None, PauseReason.LINKEDIN_WARNING, "e2e")
        await first.deps.notifications.append(
            (await first.deps.notifications.recent(MEMBER, channel=CONSOLE_CHANNEL))[0].model_copy(
                update={"id": first.deps.notifications.new_id()}
            )
        )
        alerts = await first.deps.notifications.recent(MEMBER, channel=CONSOLE_CHANNEL)
        assert len(alerts) == 2
        assert await first.deps.notifications.dismiss(MEMBER, alerts[0].id)
        assert first.deps.dispatcher is not None
        [console_result, _] = await first.deps.dispatcher.notify(_ONCE)
        assert console_result.delivered
    finally:
        await first.engine.close()

    again = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    try:
        kept = await again.deps.notifications.recent(MEMBER, channel=CONSOLE_CHANNEL)
        kinds = [r.notification.kind for r in kept]
        assert kinds == [NotificationKind.OTHER, NotificationKind.PAUSED]  # one was dismissed
        # The dedupe state is durable too: the same key is not recorded again.
        assert again.deps.dispatcher is not None
        [second, _] = await again.deps.dispatcher.notify(_ONCE)
        assert (second.delivered, second.detail) == (False, "duplicate")
    finally:
        await again.engine.close()


async def test_sheet_sync_is_wired_and_off_until_enabled(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    try:
        sync = console.deps.sheet_sync
        assert sync is not None
        await console.deps.configs.save(asha_config())
        assert (await sync.sync(MEMBER, [])).detail == "sync_disabled"
        await console.deps.configs.save(
            asha_config(sheet={"google_sheet_id": "sheet-1", "sync_enabled": True})
        )
        # Enabled, but the admin has not stored the service account key yet.
        assert (await sync.sync(MEMBER, [])).detail == "service_account_missing"
    finally:
        await console.engine.close()


async def test_build_console_schedules_the_sheet_sync(tmp_path: Path) -> None:
    """E7: "Sync now" and the maintenance timer share the one service-account sync."""
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    try:
        syncer = console.runtime.maintenance.sheets
        assert isinstance(syncer, SheetSyncer)
        assert syncer.sync is console.deps.sheet_sync
    finally:
        await console.engine.close()


async def test_the_sheet_sync_runs_from_maintenance_every_hour(tmp_path: Path) -> None:
    clock = MutableClock(datetime(2026, 11, 30, 4, 0, tzinfo=UTC))
    enabled = asha_config(sheet={"google_sheet_id": "sheet-1", "sync_enabled": True})
    off = SnoozeHireConfig(member_id="bo")
    configs = StaticConfigProvider([enabled, off])
    engine = build_engine(
        EngineSettings(data_dir=tmp_path / "data"),
        configs=configs,
        driver=FakeDriver(),
        clock=clock,
        sleeper=no_sleep,
    )
    await engine.prepare(migrate=True)
    backend = FakeSheetsBackend()

    async def factory() -> SheetsBackend:
        return backend

    sync = GoogleSheetsSync(
        configs=InMemoryConfigStore([enabled, off]),
        backend_factory=factory,
        kill_switch=engine.policy.kill_switch,
    )

    async def members() -> list[MemberId]:
        return [MEMBER, "bo"]

    maintenance = RuntimeMaintenance.for_engine(engine, members)
    maintenance.sheets = SheetSyncer(
        sync=sync, store=engine.store, configs=configs, audit=engine.audit
    )
    try:
        await engine.store.upsert_posting(
            MEMBER, job_posting("backend-1", "http://acme-careers.localhost:8000")
        )
        assert (await maintenance.tick()).sheets == [MEMBER]
        assert list(backend.sheets) == [("sheet-1", WORKSHEET_TITLE)]  # Bo's sync is off
        sheet = backend.sheets[("sheet-1", WORKSHEET_TITLE)]
        assert (sheet.cleared, len(sheet.values)) == (1, 2)  # the header and one job

        clock.advance(minutes=10)
        assert (await maintenance.tick()).sheets == []  # not due yet
        assert sheet.cleared == 1

        await engine.policy.kill_switch.engage(member_id=MEMBER, reason="e2e", actor="member:asha")
        clock.advance(hours=1)
        assert (await maintenance.tick()).sheets == []
        assert sheet.cleared == 1  # H7: nothing is written while the switch is engaged
        await engine.policy.kill_switch.release(member_id=MEMBER, actor="member:asha")
        clock.advance(minutes=1)
        assert (await maintenance.tick()).sheets == [MEMBER]  # caught up on the next tick
        assert sheet.cleared == 2

        events = await engine.audit.list_for_member(MEMBER, action="sheet.sync")
        assert [(e.outcome, e.details["rows"]) for e in events] == [("ok", 1), ("ok", 1)]
    finally:
        await engine.close()


async def test_a_parked_job_alert_reaches_the_console_log(tmp_path: Path) -> None:
    """E6, BF11: the job workflow's park alert goes through the engine notifier (the
    relay) to the dispatcher: console log first, then email."""
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    try:
        assert console.engine.services.notifier is not None
        await console.deps.configs.save(asha_config())
        posting = job_posting("backend-1", "http://acme-careers.localhost:8000").model_copy(
            update={"apply_route": ApplyRoute(kind=ApplyRouteKind.LINKEDIN_DM)}
        )
        created = await console.engine.store.upsert_posting(MEMBER, posting)
        await console.engine.store.transition(
            MEMBER,
            created.opportunity.id,
            LifecycleState.SCREENED_ELIGIBLE,
            reason="screening",
            actor="engine",
        )
        report = await console.engine.run_job(MEMBER, created.opportunity.id)
        assert report.status is JobRunStatus.PARKED, report.model_dump_json()
        parked = [
            r
            for r in await console.deps.notifications.recent(MEMBER)
            if r.notification.kind is NotificationKind.PARKED
        ]
        assert sorted(r.channel for r in parked) == ["console", "email"]
        [alert] = [r for r in parked if r.channel == CONSOLE_CHANNEL]
        assert alert.notification.park_reason is ParkReason.DM_OR_COMMENT
        assert alert.notification.opportunity_id == created.opportunity.id
    finally:
        await console.engine.close()


# --------------------------------------------------------------------------- digest


async def test_build_console_sends_the_digest_from_maintenance(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    try:
        assert isinstance(console.runtime.maintenance.digests, DigestSender)
    finally:
        await console.engine.close()


async def test_the_daily_digest_goes_out_from_maintenance_once(tmp_path: Path) -> None:
    at = datetime(2026, 11, 30, 4, 0, tzinfo=UTC)  # 09:30 in Asia/Kolkata, past 08:00
    configs = StaticConfigProvider([asha_config()])
    engine = build_engine(
        EngineSettings(data_dir=tmp_path / "data"),
        configs=configs,
        driver=FakeDriver(),
        clock=lambda: at,
        sleeper=no_sleep,
    )
    await engine.prepare(migrate=True)
    mail = FakeMailConnector()

    async def mail_for(member_id: MemberId) -> FakeMailConnector:
        del member_id
        return mail

    email = EmailNotifier(
        configs=InMemoryConfigStore([asha_config()]),
        mail_for=mail_for,
        policy=engine.policy,
        queue=InMemoryDigestQueue(),
        clock=lambda: at,
    )

    async def members() -> list[MemberId]:
        return [MEMBER]

    maintenance = RuntimeMaintenance.for_engine(engine, members)
    maintenance.digests = DigestSender(email=email, configs=configs)
    try:
        queued = await email.notify(
            Notification(
                member_id=MEMBER,
                kind=NotificationKind.PARKED,
                priority=Priority.NORMAL,
                title="Backend Engineer at Acme Careers Testbed is parked",
            )
        )
        assert queued.detail == "queued_for_digest"

        report = await maintenance.tick()
        assert report.digests == [MEMBER]
        [digest] = mail.sent
        assert "Daily summary" in digest.subject
        assert "is parked" in digest.body_text

        again = await maintenance.tick()
        assert again.digests == []
        assert len(mail.sent) == 1  # one digest per member per local day
    finally:
        await engine.close()


async def test_console_email_channel_spends_no_key_before_the_mailbox_exists(
    tmp_path: Path,
) -> None:
    """The console's ``email`` channel on the engine's SQL policy (E6, H7): while the
    member's mailbox is not set up, an alert and the digest come back
    ``mail_not_configured`` and their idempotency keys are released, so both still go
    out, once, when the mailbox exists the same day."""
    data_dir = tmp_path / "data"
    provider = FileConfigProvider(data_dir)
    configs = FileConfigStore(provider)
    await configs.save(asha_config())
    holder: dict[MemberId, FakeMailConnector] = {}
    engine = build_engine(
        EngineSettings(data_dir=data_dir),
        configs=provider,
        driver=FakeDriver(),
        mail=lambda member_id: holder.get(member_id),
        sleeper=no_sleep,
    )
    await engine.prepare(migrate=True)
    email = email_channel(engine, configs)
    alert = Notification(
        member_id=MEMBER,
        kind=NotificationKind.KILL_SWITCH,
        title="SnoozeHire stopped everything",
        dedupe_key="kill_switch:asha:1",
    )
    try:
        missed = await email.notify(alert)
        assert not missed.delivered
        assert missed.detail == "mail_not_configured"
        missed_digest = await email.send_digest(MEMBER)
        assert missed_digest.detail == "mail_not_configured"
        assert await _send_email_keys(engine) == {}, "no key may stay reserved or uncertain"

        mail = FakeMailConnector()
        holder[MEMBER] = mail
        sent = await email.notify(alert)
        assert sent.delivered, sent.detail
        digest = await email.send_digest(MEMBER)
        assert digest.delivered, digest.detail
        assert mail.sent[0].subject == "[SnoozeHire] SnoozeHire stopped everything"
        assert mail.sent[1].subject.startswith("[SnoozeHire] Daily summary for ")
        # Each went out exactly once: the keys are now spent.
        assert (await email.notify(alert)).detail == "policy:idempotency_conflict"
        assert (await email.send_digest(MEMBER)).detail == "policy:idempotency_conflict"
        assert len(mail.sent) == 2
    finally:
        await engine.close()


async def _send_email_keys(engine: Engine) -> dict[str, str]:
    """Every ``send_email`` idempotency key in the engine's database, with its status."""
    async with engine.db.session() as session:
        rows = (await session.execute(select(IdempotencyKeyRow))).scalars().all()
    return {r.key: r.status for r in rows if r.key.startswith("send_email:")}
