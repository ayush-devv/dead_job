"""Live checks against the real WhatsApp Cloud API and Google Sheets.

Skipped by default (``-m "not live"`` in the pytest config). Run by hand with real,
owner-provided credentials in environment variables, never committed:

* WhatsApp: ``SNOOZEHIRE_LIVE_WA_TOKEN``, ``SNOOZEHIRE_LIVE_WA_PHONE_ID``,
  ``SNOOZEHIRE_LIVE_WA_TO`` (a test recipient) and optionally
  ``SNOOZEHIRE_LIVE_WA_TEMPLATE`` (default ``snoozehire_alert``).
* Google Sheets: ``SNOOZEHIRE_LIVE_SA_JSON`` (path to the service account key) and
  ``SNOOZEHIRE_LIVE_SHEET_ID`` (a sheet shared with that service account).
"""

from __future__ import annotations

import os

import anyio
import pytest

from snoozehire.console.memory import InMemoryConfigStore
from snoozehire.contracts.config import NotifyConfig, SheetConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import Notification, NotificationKind, SheetRow
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.notify.sheets import (
    SERVICE_ACCOUNT_SECRET,
    GoogleSheetsSync,
    service_account_backend_factory,
)
from snoozehire.notify.whatsapp import (
    SERVER_SECRETS_OWNER,
    WhatsAppCloudClient,
    WhatsAppNotifier,
    WhatsAppSettings,
)
from tests.console.fakes import InMemorySecretStore
from tests.contracts.fakes import InMemoryKillSwitch

pytestmark = pytest.mark.live


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.skip(f"set {name} to run this live test")
    return value


async def test_live_whatsapp_template_alert() -> None:
    token = _env("SNOOZEHIRE_LIVE_WA_TOKEN")
    settings = WhatsAppSettings(
        enabled=True,
        phone_number_id=_env("SNOOZEHIRE_LIVE_WA_PHONE_ID"),
        default_template=os.environ.get("SNOOZEHIRE_LIVE_WA_TEMPLATE", "snoozehire_alert"),
    )
    secrets = InMemorySecretStore({f"vault://{SERVER_SECRETS_OWNER}/whatsapp/access_token": token})
    configs = InMemoryConfigStore(
        [
            SnoozeHireConfig(
                member_id="asha",
                notify=NotifyConfig(whatsapp_number=_env("SNOOZEHIRE_LIVE_WA_TO")),
            )
        ]
    )
    async with WhatsAppCloudClient(settings, secrets) as client:
        notifier = WhatsAppNotifier(client=client, configs=configs, settings=settings)
        result = await notifier.notify(
            Notification(
                member_id="asha",
                kind=NotificationKind.OTHER,
                title="SnoozeHire live test",
                body="If you can read this, WhatsApp alerts work.",
            )
        )
    assert result.delivered, result.detail


async def test_live_google_sheets_sync() -> None:
    key = await anyio.Path(_env("SNOOZEHIRE_LIVE_SA_JSON")).read_text(encoding="utf-8")
    sheet_id = _env("SNOOZEHIRE_LIVE_SHEET_ID")
    secrets = InMemorySecretStore({SERVICE_ACCOUNT_SECRET.uri: key})
    configs = InMemoryConfigStore(
        [
            SnoozeHireConfig(
                member_id="asha", sheet=SheetConfig(google_sheet_id=sheet_id, sync_enabled=True)
            )
        ]
    )
    sync = GoogleSheetsSync(
        configs=configs,
        backend_factory=service_account_backend_factory(secrets),
        kill_switch=InMemoryKillSwitch(),
    )
    row = SheetRow(
        opportunity_id="live-test-1",
        status=LifecycleState.DISCOVERED,
        company="Acme Testbed",
        role="=SUM(1,1) must stay text",
    )
    result = await sync.sync("asha", [row])
    assert result.ok, result.detail
