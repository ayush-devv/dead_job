"""Email notifications: instant mail for offers, interviews, assessments and safety alerts,
plus a daily digest of everything else (E6, H7, ADR-0008, ADR-0006).

* The only recipient is the member's **own** address (``config.mail.address``): the
  notifier has no way to mail anyone else, and the policy service checks it again for
  every self-notice.
* Every send goes through the policy layer (BUILD_BRIEF rule 3): ``authorize`` a
  ``send_email`` side effect with a deterministic idempotency key and
  ``self_notice`` set, send through the member's :class:`MailConnector`, then
  ``complete`` it with :func:`~snoozehire.mail.connector.send_outcome` (an uncertain send
  keeps its key). The connector is opened only after ``authorize``; when it cannot be
  (no mailbox set up: ``mail_not_configured``, or any other error) nothing was sent, so
  the key is released (``NOT_PERFORMED``) and a later attempt can still mail it. Only an
  exception from the send itself is ``UNCERTAIN``. A refusal (kill switch, paused
  ``monitor`` module, duplicate key) comes back as an undelivered :class:`NotifyResult`,
  never as an exception.
* **Safety alerts** (:data:`~snoozehire.notify.dispatcher.SAFETY_KINDS`: kill switch,
  pause, invalid token) are mailed at once, digest or not, as ``SelfNotice.SAFETY``: the
  policy lets them past the kill switch and the pauses they report (H7). A member whose
  only channel is email still learns that everything stopped.
* Self-notifications charge no outreach budget (``emails_per_day`` is the S6 outreach
  cap) and ignore the ``outreach_send`` switch, so a busy outreach day can never swallow
  an offer alert.
* The digest key is ``("digest", <local date>)``: one digest per member per day, even if
  the scheduler fires twice.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.connectors import (
    NOTICE_SUBJECT_PREFIX,
    MailConnector,
    Notification,
    NotificationKind,
    NotifyResult,
    OutgoingEmail,
    Priority,
    deterministic_message_id,
)
from snoozehire.contracts.errors import ConfigError, SnoozeHireError
from snoozehire.contracts.policy import (
    IdempotencyKey,
    ModuleName,
    PolicyService,
    SelfNotice,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.contracts.tools import SendStatus
from snoozehire.mail.connector import send_outcome

from .dispatcher import SAFETY_KINDS
from .email_html import alert_html, console_url, digest_html
from .text import one_line

__all__ = [
    "INSTANT_EMAIL_KINDS",
    "DigestQueue",
    "EmailNotifier",
    "InMemoryDigestQueue",
    "MailConnectorFactory",
    "MemberConfigs",
    "compose_digest",
    "digest_due",
    "local_date",
]

INSTANT_EMAIL_KINDS: frozenset[NotificationKind] = frozenset(
    {NotificationKind.OFFER, NotificationKind.INTERVIEW, NotificationKind.ASSESSMENT}
)
"""Kinds mailed at once (ADR-0008: "instant mail for offers, interviews and assessments")."""

MailConnectorFactory = Callable[[MemberId], Awaitable[MailConnector]]
"""Returns the member's own mail connector (ADR-0006)."""

_SUBJECT_PREFIX = NOTICE_SUBJECT_PREFIX  # the mail monitor skips mail carrying it


@runtime_checkable
class MemberConfigs(Protocol):
    """Read access to a member's validated config (G1). The console's config store and
    core's config loader both satisfy it."""

    async def load(self, member_id: MemberId) -> SnoozeHireConfig | None:
        """Return the member's config, or None when the member has none yet."""
        ...


@runtime_checkable
class DigestQueue(Protocol):
    """Notifications waiting for the member's daily digest."""

    async def add(self, notification: Notification) -> None:
        """Queue ``notification``; a repeated ``dedupe_key`` is queued once."""
        ...

    async def drain(self, member_id: MemberId) -> list[Notification]:
        """Return and remove the member's queued notifications, oldest first."""
        ...

    async def restore(self, notifications: Sequence[Notification]) -> None:
        """Put back notifications whose digest was not sent."""
        ...


class InMemoryDigestQueue:
    """A :class:`DigestQueue` held in memory (tests and the laptop demo)."""

    def __init__(self) -> None:
        self._items: dict[str, list[Notification]] = {}

    async def add(self, notification: Notification) -> None:
        """Queue ``notification`` unless its dedupe key is already queued."""
        items = self._items.setdefault(notification.member_id, [])
        key = notification.dedupe_key
        if key and any(n.dedupe_key == key for n in items):
            return
        items.append(notification)

    async def drain(self, member_id: MemberId) -> list[Notification]:
        """Return and clear the member's queue."""
        items = self._items.pop(member_id, [])
        return sorted(items, key=lambda n: n.created_at)

    async def restore(self, notifications: Sequence[Notification]) -> None:
        """Re-queue ``notifications``."""
        for notification in notifications:
            await self.add(notification)


def local_date(config: SnoozeHireConfig, moment: datetime) -> date:
    """The member's calendar date at ``moment`` (their time zone, else UTC)."""
    return moment.astimezone(ZoneInfo(config.timezone or "UTC")).date()


def digest_due(config: SnoozeHireConfig, now: datetime, last_sent_on: date | None) -> bool:
    """True when today's digest should go out: digests on, the member's local hour has
    reached ``notify.digest_hour`` and no digest went out today (E6)."""
    if not config.notify.email_digest:
        return False
    local = now.astimezone(ZoneInfo(config.timezone or "UTC"))
    if local.hour < config.notify.digest_hour:
        return False
    return last_sent_on is None or last_sent_on < local.date()


def compose_digest(
    items: Sequence[Notification], *, day: date, extra_lines: Sequence[str] = ()
) -> tuple[str, str]:
    """Return ``(subject, body)`` of the digest for ``day``. Plain text only."""
    subject = f"{_SUBJECT_PREFIX} Daily summary for {day.isoformat()}"
    lines = [f"SnoozeHire daily summary, {day.isoformat()}", ""]
    if extra_lines:
        lines.extend(one_line(line, 300) for line in extra_lines)
        lines.append("")
    if items:
        lines.append(f"{len(items)} update(s) since the last summary:")
        for item in items:
            label = item.kind.value.replace("_", " ")
            text = f"- [{label}] {one_line(item.title, 200)}"
            if item.body:
                text += f": {one_line(item.body, 300)}"
            lines.append(text)
            if item.link:
                lines.append(f"  {one_line(item.link, 500)}")
    else:
        lines.append("No new updates.")
    lines.extend(["", "Open the SnoozeHire console for details and the Needs attention list."])
    return subject, "\n".join(lines) + "\n"


def _fingerprint(notification: Notification) -> str:
    raw = "\x1f".join(
        [
            notification.kind.value,
            notification.opportunity_id or "",
            notification.title,
            notification.created_at.isoformat(),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class EmailNotifier:
    """The ``email`` channel: instant alerts for high-signal kinds, a digest for the rest."""

    def __init__(
        self,
        *,
        configs: MemberConfigs,
        mail_for: MailConnectorFactory,
        policy: PolicyService,
        queue: DigestQueue,
        message_domain: str | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """``message_domain`` overrides the Message-ID domain; by default it is the
        member's sending domain, which the real connector requires (ADR-0006)."""
        self._configs = configs
        self._mail_for = mail_for
        self._policy = policy
        self._queue = queue
        self._domain = message_domain
        self._clock = clock

    @property
    def name(self) -> str:
        """Channel name."""
        return "email"

    async def notify(self, notification: Notification) -> NotifyResult:
        """Mail safety alerts, offers, interviews and assessments now; queue the rest
        for the digest."""
        config = await self._configs.load(notification.member_id)
        address = _own_address(config)
        if config is None or address is None:
            return NotifyResult(channel=self.name, delivered=False, detail="mail_not_configured")
        safety = notification.kind in SAFETY_KINDS
        if (
            safety
            or notification.kind in INSTANT_EMAIL_KINDS
            or (notification.priority is Priority.HIGH and not config.notify.email_digest)
        ):
            subject = f"{_SUBJECT_PREFIX} {one_line(notification.title, 150)}"
            body = _instant_body(notification)
            html = alert_html(notification, console=console_url(config))
            key_part = notification.dedupe_key or _fingerprint(notification)
            notice = SelfNotice.SAFETY if safety else SelfNotice.ROUTINE
            return await self._send(
                notification.member_id, config, address, subject, (body, html), key_part, notice
            )
        if not config.notify.email_digest:
            return NotifyResult(channel=self.name, delivered=False, detail="digest_off")
        await self._queue.add(notification)
        return NotifyResult(channel=self.name, delivered=False, detail="queued_for_digest")

    async def send_digest(
        self, member_id: MemberId, *, extra_lines: Sequence[str] = ()
    ) -> NotifyResult:
        """Send today's digest (once per local day). Queued items are put back when the
        digest could not be sent."""
        config = await self._configs.load(member_id)
        address = _own_address(config)
        if config is None or address is None:
            return NotifyResult(channel=self.name, delivered=False, detail="mail_not_configured")
        if not config.notify.email_digest:
            return NotifyResult(channel=self.name, delivered=False, detail="digest_off")
        items = await self._queue.drain(member_id)
        day = local_date(config, self._clock())
        subject, body = compose_digest(items, day=day, extra_lines=extra_lines)
        html = digest_html(items, day=day, extra_lines=extra_lines, console=console_url(config))
        key_part = f"digest:{day.isoformat()}"
        result = await self._send(
            member_id, config, address, subject, (body, html), key_part, SelfNotice.ROUTINE
        )
        if not result.delivered:
            await self._queue.restore(items)
        return result

    async def _send(
        self,
        member_id: MemberId,
        config: SnoozeHireConfig,
        address: str,
        subject: str,
        bodies: tuple[str, str],
        key_part: str,
        notice: SelfNotice,
    ) -> NotifyResult:
        """Send ``bodies`` (plain text, HTML) to the member's own address."""
        body, html = bodies
        key = IdempotencyKey(
            kind=SideEffectKind.SEND_EMAIL, member_id=member_id, parts=("notify", key_part)
        )
        request = SideEffectRequest(
            kind=SideEffectKind.SEND_EMAIL,
            member_id=member_id,
            module=ModuleName.MONITOR,
            idempotency_key=key,
            charges=[],
            reason=f"{notice.value} notification email to the member's own address",
            recipient=address,
            self_notice=notice,
        )
        # Built before the key is reserved: nothing between ``authorize`` and the send
        # may fail without the policy hearing how it ended.
        message = OutgoingEmail(
            member_id=member_id,
            to=address,
            subject=subject,
            body_text=body,
            body_html=html,
            message_id=deterministic_message_id(key, self._domain or _sending_domain(config)),
            idempotency_key=key,
        )
        try:
            authorization = await self._policy.authorize(request)
        except SnoozeHireError as exc:
            return NotifyResult(channel=self.name, delivered=False, detail=f"policy:{exc.code}")
        try:
            # Opened only after the policy allowed the send (never under the kill switch).
            connector = await self._mail_for(member_id)
        except Exception as exc:
            # No mailbox, so nothing left: release the key for a later attempt.
            await self._policy.complete(authorization, SideEffectOutcome.NOT_PERFORMED)
            detail = (
                "mail_not_configured"
                if isinstance(exc, ConfigError)
                else f"error:{type(exc).__name__}"
            )
            return NotifyResult(channel=self.name, delivered=False, detail=detail)
        try:
            sent = await connector.send(message)
        except Exception as exc:
            # The mail may or may not have left: keep the key consumed (BF2-style).
            await self._policy.complete(authorization, SideEffectOutcome.UNCERTAIN)
            return NotifyResult(
                channel=self.name, delivered=False, detail=f"error:{type(exc).__name__}"
            )
        await self._policy.complete(authorization, send_outcome(sent))
        delivered = sent.status in {SendStatus.SENT, SendStatus.DUPLICATE}
        return NotifyResult(channel=self.name, delivered=delivered, detail=sent.status.value)


def _own_address(config: SnoozeHireConfig | None) -> str | None:
    if config is None or not config.mail.enabled or config.mail.address is None:
        return None
    return str(config.mail.address)


def _sending_domain(config: SnoozeHireConfig) -> str:
    """The domain the member's mail goes out from (the separate sender mailbox, M3, or
    the member's own): the connector only sends Message-IDs on it."""
    sender = config.mail.sender_address or config.mail.address
    return str(sender or "").rpartition("@")[2].lower() or "snoozehire.local"


def _instant_body(notification: Notification) -> str:
    lines = [one_line(notification.title, 200), ""]
    if notification.body:
        lines.extend([notification.body.strip()[:4000], ""])
    if notification.link:
        lines.extend([one_line(notification.link, 500), ""])
    lines.append("Open the SnoozeHire console for details.")
    return "\n".join(lines) + "\n"
