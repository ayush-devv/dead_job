"""Fan one notification out to the console and the member's channels (E6, H7, X3, ADR-0008).

Order of checks for each external channel (WhatsApp, email, ...):

1. **Console first, always** (ADR-0008): the record lands in the :class:`NotificationLog`
   that the Needs attention view reads, even when every other channel is off or failing.
2. **Dedupe:** a ``dedupe_key`` already delivered on a channel is not sent again (E6).
3. **Kill switch:** while the member's (or the global) kill switch is engaged, only safety
   alerts (kill switch, pause, invalid token) leave the engine (H7). Everything else stays
   in the console.
4. **Daily cap** per channel, so a burst of parked jobs cannot spam the member's phone or
   run up WhatsApp template fees.
5. The channel itself: email goes through ``PolicyService.authorize`` (see
   :mod:`.email_digest`); every outcome is audited (SEC4, PR-6).

Channel errors never propagate: one broken channel must not stop the others.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.connectors import Notification, NotificationKind, Notifier, NotifyResult
from snoozehire.contracts.policy import AuditEvent, AuditSink, KillSwitch

from .log import CONSOLE_CHANNEL, NotificationLog, NotificationRecord

__all__ = [
    "DEFAULT_MAX_PER_CHANNEL_PER_DAY",
    "SAFETY_KINDS",
    "NotificationDispatcher",
]

SAFETY_KINDS: frozenset[NotificationKind] = frozenset(
    {NotificationKind.KILL_SWITCH, NotificationKind.PAUSED, NotificationKind.TOKEN_INVALID}
)
"""Alerts that still go out while the kill switch is engaged (H7): the member must learn
that everything stopped, or that their token needs replacing."""

DEFAULT_MAX_PER_CHANNEL_PER_DAY = 30
"""Rolling 24-hour cap per member and external channel."""

_WINDOW = timedelta(hours=24)


class NotificationDispatcher:
    """Deliver :class:`Notification` objects to the console and every configured channel."""

    def __init__(
        self,
        *,
        log: NotificationLog,
        kill_switch: KillSwitch,
        audit: AuditSink,
        channels: Sequence[Notifier] = (),
        max_per_channel_per_day: int = DEFAULT_MAX_PER_CHANNEL_PER_DAY,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if max_per_channel_per_day < 1:
            msg = "max_per_channel_per_day must be at least 1"
            raise ValueError(msg)
        names = [c.name for c in channels]
        if CONSOLE_CHANNEL in names or len(names) != len(set(names)):
            msg = f"channel names must be unique and not {CONSOLE_CHANNEL!r}: {names}"
            raise ValueError(msg)
        self._log = log
        self._kill = kill_switch
        self._audit = audit
        self._channels = tuple(channels)
        self._cap = max_per_channel_per_day
        self._clock = clock

    @property
    def channel_names(self) -> tuple[str, ...]:
        """Names of the external channels, in delivery order."""
        return tuple(c.name for c in self._channels)

    async def notify(self, notification: Notification) -> list[NotifyResult]:
        """Record ``notification`` in the console and send it to each channel.

        Returns one :class:`NotifyResult` per channel, the console first.
        """
        results = [await self._to_console(notification)]
        killed = await self._kill.is_engaged(notification.member_id)
        for channel in self._channels:
            result = await self._to_channel(channel, notification, killed=killed)
            results.append(result)
        return results

    async def _to_console(self, notification: Notification) -> NotifyResult:
        key = notification.dedupe_key
        if key and await self._log.was_delivered(notification.member_id, CONSOLE_CHANNEL, key):
            return NotifyResult(channel=CONSOLE_CHANNEL, delivered=False, detail="duplicate")
        await self._record(CONSOLE_CHANNEL, notification, delivered=True, detail="")
        return NotifyResult(channel=CONSOLE_CHANNEL, delivered=True)

    async def _to_channel(
        self, channel: Notifier, notification: Notification, *, killed: bool
    ) -> NotifyResult:
        name = channel.name
        member = notification.member_id
        skip: str | None = None
        key = notification.dedupe_key
        if key and await self._log.was_delivered(member, name, key):
            skip = "duplicate"
        elif killed and notification.kind not in SAFETY_KINDS:
            skip = "kill_switch"
        elif await self._log.delivered_count_since(member, name, self._clock() - _WINDOW) >= (
            self._cap
        ):
            skip = "daily_cap"
        if skip is not None:
            result = NotifyResult(channel=name, delivered=False, detail=skip)
            await self._audit_result(notification, result, outcome="skipped")
            return result
        try:
            result = await channel.notify(notification)
        except Exception as exc:  # one broken channel must not stop the others
            result = NotifyResult(
                channel=name, delivered=False, detail=f"error:{type(exc).__name__}"
            )
        if result.channel != name:
            result = result.model_copy(update={"channel": name})
        await self._record(name, notification, delivered=result.delivered, detail=result.detail)
        await self._audit_result(
            notification, result, outcome="delivered" if result.delivered else "not_delivered"
        )
        return result

    async def _record(
        self, channel: str, notification: Notification, *, delivered: bool, detail: str
    ) -> None:
        await self._log.append(
            NotificationRecord(
                id=self._log.new_id(),
                member_id=notification.member_id,
                channel=channel,
                notification=notification,
                delivered=delivered,
                detail=detail,
                at=self._clock(),
            )
        )

    async def _audit_result(
        self, notification: Notification, result: NotifyResult, *, outcome: str
    ) -> None:
        await self._audit.record(
            AuditEvent(
                member_id=notification.member_id,
                actor="engine",
                action="notify.send",
                target=result.channel,
                outcome=outcome,
                reason=result.detail,
                details={
                    "kind": notification.kind.value,
                    "priority": notification.priority.value,
                    "opportunity_id": notification.opportunity_id,
                    "dedupe_key": notification.dedupe_key,
                },
                at=self._clock(),
            )
        )
