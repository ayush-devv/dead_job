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
  engaged.
* **Digest** (:class:`DigestSender`): the daily email of everything that was not
  mailed at once, sent by the runtime's maintenance timer at ``notify.digest_hour``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import yaml

from snoozehire.console.numbers import ConfigRegisteredNumbers
from snoozehire.console.ports import ConfigStore, MemberDirectory
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import ConfigProvider
from snoozehire.contracts.connectors import SecretStore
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
    "WhatsAppWiring",
    "build_whatsapp",
    "load_whatsapp_settings",
    "sheet_sync",
]

_log = logging.getLogger(__name__)

_DONE_FOR_TODAY = frozenset({"policy:idempotency_conflict", "mail_not_configured", "digest_off"})
"""Digest outcomes not worth retrying today: already sent (the key is the local date),
no mailbox, or digests switched off. Anything else (the kill switch, a pause, an SMTP
error) is retried on the next maintenance tick."""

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
