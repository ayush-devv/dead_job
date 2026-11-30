"""Notification channels on the engine: WhatsApp, Google Sheets and the daily email
digest (E6, E7, H7, ADR-0008).

* **WhatsApp** is a server-level setting the admin makes once: ``whatsapp.yaml`` in the
  data directory (or ``$SNOOZEHIRE_WHATSAPP_CONFIG``) holds the
  :class:`~snoozehire.notify.whatsapp.WhatsAppSettings` (no secret values; the access
  token, app secret and verify token live in the vault under the server owner). When
  the file is there, :func:`build_whatsapp` makes the ``whatsapp`` channel (template
  alerts to each member's registered number) and the webhook (signed, registered
  numbers, fixed commands, no model). The webhook is served on its own port by
  ``console serve --server`` (:func:`snoozehire.console.cli.serve`), the port Tailscale
  Funnel points at, so a Funnel request can never reach a console route.
* **Google Sheets** (:func:`sheet_sync`): one-way sync with a service account key from
  the vault, only for a member whose config enables it, never while the kill switch is
  engaged. The console's "Sync now" button uses it, and :class:`SheetSyncer` keeps the
  sheet in step from the runtime's maintenance timer (every hour by default).
* **Digest** (:class:`DigestSender`): the daily email of everything that was not
  mailed at once, sent by the runtime's maintenance timer at ``notify.digest_hour``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

from snoozehire.console.numbers import ConfigRegisteredNumbers
from snoozehire.console.ports import ConfigStore, MemberDirectory
from snoozehire.console.sheet import sheet_rows
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import ConfigProvider
from snoozehire.contracts.connectors import SecretStore, SheetSync
from snoozehire.contracts.jobs import OpportunityStore
from snoozehire.contracts.policy import AuditEvent, AuditSink
from snoozehire.notify.email_digest import EmailNotifier, digest_due, local_date
from snoozehire.notify.sheets import GoogleSheetsSync, service_account_backend_factory
from snoozehire.notify.whatsapp import WhatsAppCloudClient, WhatsAppNotifier, WhatsAppSettings
from snoozehire.notify.whatsapp_webhook import (
    InMemorySeenMessages,
    WhatsAppCommandHandler,
    WhatsAppWebhook,
)

from .engine import Engine

__all__ = [
    "WHATSAPP_CONFIG_ENV",
    "DigestSender",
    "SheetSyncer",
    "WhatsAppWiring",
    "build_whatsapp",
    "load_whatsapp_settings",
    "sheet_sync",
]

_log = logging.getLogger(__name__)

_DONE_FOR_TODAY = frozenset({"policy:idempotency_conflict", "mail_not_configured", "digest_off"})
"""Digest outcomes not worth retrying today: already sent (the key is the local date),
no mailbox (none in the config, or no connector set up for it), or digests switched off.
Anything else is retried on the next maintenance tick: the kill switch, a pause, a send
that provably failed (the key was released), or an error opening the mailbox. A send
that may have left (an exception from the send itself) keeps the day's key, so its
retry is refused as ``idempotency_conflict`` and no second digest can go out."""

WHATSAPP_CONFIG_ENV = "SNOOZEHIRE_WHATSAPP_CONFIG"
"""Overrides where the server's WhatsApp settings file is read from."""


def load_whatsapp_settings(
    data_dir: Path, environ: Mapping[str, str] | None = None
) -> WhatsAppSettings | None:
    """The server's WhatsApp settings, or None when WhatsApp is not set up (no file)."""
    env = os.environ if environ is None else environ
    path = Path(env.get(WHATSAPP_CONFIG_ENV) or data_dir / "whatsapp.yaml")
    if not path.is_file():
        return None
    raw: object = yaml.safe_load(path.read_text("utf-8")) or {}
    return WhatsAppSettings.model_validate(raw)


@dataclass(frozen=True, slots=True)
class WhatsAppWiring:
    """The WhatsApp channel and webhook on one Cloud API client."""

    client: WhatsAppCloudClient
    notifier: WhatsAppNotifier
    webhook: WhatsAppWebhook


def build_whatsapp(
    settings: WhatsAppSettings,
    *,
    engine: Engine,
    secrets: SecretStore,
    members: MemberDirectory,
    configs: ConfigStore,
) -> WhatsAppWiring:
    """The ``whatsapp`` channel and the webhook (E6, H7): commands go through the
    engine's policy service, and a number counts only for the one active member who
    registered it."""
    client = WhatsAppCloudClient(settings, secrets)
    handler = WhatsAppCommandHandler(
        policy=engine.policy,
        store=engine.store,
        audit=engine.audit,
        numbers=ConfigRegisteredNumbers(members=members, configs=configs),
        seen=InMemorySeenMessages(),
        replies=client,
        max_age_seconds=settings.max_command_age_seconds,
    )
    return WhatsAppWiring(
        client=client,
        notifier=WhatsAppNotifier(client=client, configs=configs, settings=settings),
        webhook=WhatsAppWebhook(settings=settings, secrets=secrets, handler=handler),
    )


def sheet_sync(engine: Engine, configs: ConfigStore, secrets: SecretStore) -> GoogleSheetsSync:
    """The one-way Google Sheets sync (E7): the service account key is read from the
    vault at each sync; a member without ``sheet.sync_enabled`` is never synced."""
    return GoogleSheetsSync(
        configs=configs,
        backend_factory=service_account_backend_factory(secrets),
        kill_switch=engine.policy.kill_switch,
    )


@dataclass(slots=True)
class DigestSender:
    """Sends each member's daily digest once their local ``notify.digest_hour`` has
    passed (E6). The digest's idempotency key is the member's local date, so a restart
    on the same day never mails a second one."""

    email: EmailNotifier
    configs: ConfigProvider
    sent_on: dict[MemberId, date] = field(default_factory=dict[MemberId, date])

    async def tick(self, member_id: MemberId, now: datetime) -> bool:
        """Send today's digest if it is due; True when one was delivered."""
        config = self.configs.get(member_id)
        if not digest_due(config, now, self.sent_on.get(member_id)):
            return False
        result = await self.email.send_digest(member_id)
        if result.delivered or result.detail in _DONE_FOR_TODAY:
            self.sent_on[member_id] = local_date(config, now)
        else:
            _log.warning("digest for %s not sent: %s", member_id, result.detail)
        return result.delivered


_RETRY_SOON = frozenset({"kill_switch"})
"""Sync outcomes tried again on the next maintenance tick rather than after the full
interval: nothing was written, and the sheet should catch up once the switch is off."""


@dataclass(slots=True)
class SheetSyncer:
    """Keeps each member's Google Sheet in step with the monitoring sheet (E7).

    The runtime's maintenance timer calls :meth:`tick` for every active member; a member
    whose config enables the sync is pushed at most once per ``every``. The sync itself
    refuses while the kill switch is engaged (H7) and is then tried again on the next
    tick. Each attempt is audited with the row count only."""

    sync: SheetSync
    store: OpportunityStore
    configs: ConfigProvider
    audit: AuditSink | None = None
    every: timedelta = timedelta(hours=1)
    synced_at: dict[MemberId, datetime] = field(default_factory=dict[MemberId, datetime])

    async def tick(self, member_id: MemberId, now: datetime) -> bool:
        """Push the member's sheet if it is due; True when the rows were written."""
        sheet = self.configs.get(member_id).sheet
        if not sheet.sync_enabled or not sheet.google_sheet_id:
            return False
        last = self.synced_at.get(member_id)
        if last is not None and now - last < self.every:
            return False
        result = await self.sync.sync(member_id, await sheet_rows(self.store, member_id))
        if result.detail in _RETRY_SOON:
            return False
        self.synced_at[member_id] = now
        if not result.ok:
            _log.warning("sheet sync for %s did not run: %s", member_id, result.detail)
        if self.audit is not None:
            await self.audit.record(
                AuditEvent(
                    member_id=member_id,
                    actor="engine",
                    action="sheet.sync",
                    target=self.sync.name,
                    outcome="ok" if result.ok else "failed",
                    reason=result.detail,
                    details={"rows": result.rows_written},
                )
            )
        return result.ok
