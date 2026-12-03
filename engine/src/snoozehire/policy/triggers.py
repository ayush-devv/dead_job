"""Auto-pause triggers (H7, S6, S7, R4, T4, TM3).

Each module pauses itself and notifies the member on:

* a LinkedIn (or other source) warning, restriction or re-verification page (S7):
  every module using that account pauses, and nothing works around it;
* the bounce threshold (S6): outreach pauses;
* repeated adapter failures (R4): the adapter is marked degraded and its portal's jobs
  are held (one per apply run is still tried); when its portal is unknown, apply pauses;
* the budget stop (T4): the module pauses until the member's next local midnight;
* an invalid or expired Claude token (TM3): everything pauses.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import cast

from sqlalchemy import Table, case, func, select, update

from snoozehire.config.paths import member_zone
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import ConfigProvider
from snoozehire.contracts.connectors import Notification, NotificationKind, Priority
from snoozehire.contracts.errors import AccountHealthWarning
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.store.db import Database, insert_ignore
from snoozehire.store.models import NONE, AdapterStatusRow, SignalCounterRow

from .budgets import local_day
from .service import SqlPolicyService

__all__ = ["SOURCE_MODULES", "AutoPause"]

_M = ModuleName

SOURCE_MODULES: dict[str, tuple[ModuleName, ...]] = {
    "linkedin": (_M.APPLY, _M.DISCOVERY, _M.COLLECTOR, _M.INBOX),
}
"""Modules that use each source account; any other source pauses apply and discovery."""
_DEFAULT_SOURCE_MODULES = (_M.APPLY, _M.DISCOVERY)

_SENT, _BOUNCED, _ADAPTER_FAILS = "email_sent", "email_bounced", "adapter_consecutive_failures"
_UNKNOWN_PORTAL = "unknown"
_MULTI_PORTAL_ADAPTERS = frozenset({"tier2"})
"""Adapters that serve many portals (``spine.apply.TIER2_ADAPTER``): holding the one
portal they last failed on would not stop them, so their failures pause all of apply."""


class AutoPause:
    """Records the signals behind the H7 auto-pauses and pauses through the policy."""

    def __init__(
        self,
        policy: SqlPolicyService,
        db: Database,
        configs: ConfigProvider,
        *,
        clock: Callable[[], datetime] = utc_now,
        bounce_window_days: int = 7,
        min_sends_for_rate: int = 20,
    ) -> None:
        self._policy = policy
        self._db = db
        self._configs = configs
        self._clock = clock
        self._window_days = max(1, bounce_window_days)
        self._min_sends = max(1, min_sends_for_rate)

    # ------------------------------------------------------------------ signals

    async def _bump(self, member_id: str, signal: str, subject: str, period: str) -> int:
        table = cast("Table", SignalCounterRow.__table__)
        now = self._clock()
        values = {
            "member_id": member_id,
            "signal": signal,
            "subject": subject,
            "period": period,
            "count": 0,
            "updated_at": now,
        }
        where = (
            SignalCounterRow.member_id == member_id,
            SignalCounterRow.signal == signal,
            SignalCounterRow.subject == subject,
            SignalCounterRow.period == period,
        )
        async with self._db.transaction() as session:
            await session.execute(
                insert_ignore(
                    self._db.dialect, table, values, ["member_id", "signal", "subject", "period"]
                )
            )
            await session.execute(
                update(SignalCounterRow)
                .where(*where)
                .values(count=SignalCounterRow.count + 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            count = (
                await session.execute(select(SignalCounterRow.count).where(*where))
            ).scalar_one()
        return int(count)

    def _today(self, member_id: str) -> str:
        return local_day(self._clock(), member_zone(self._configs.get(member_id)))

    # ------------------------------------------------------------------ S7 account warning

    async def account_warning(
        self, member_id: str, source: str, detail: str = ""
    ) -> tuple[ModuleName, ...]:
        """Pause every module using ``source``'s account (S7, H7); returns them."""
        modules = SOURCE_MODULES.get(source.strip().lower(), _DEFAULT_SOURCE_MODULES)
        text = f"{source}: {detail}" if detail else f"warning page on {source}"
        for module in modules:
            await self._policy.pause(member_id, module, PauseReason.LINKEDIN_WARNING, text)
        return modules

    async def on_account_warning(
        self, member_id: str, error: AccountHealthWarning
    ) -> tuple[ModuleName, ...]:
        """Handle an :class:`AccountHealthWarning` raised by a browser or source module."""
        return await self.account_warning(member_id, error.source, error.detail)

    # ------------------------------------------------------------------ S6 bounces

    async def record_email_sent(self, member_id: str) -> None:
        """Count one sent outreach email for the bounce rate."""
        await self._bump(member_id, _SENT, NONE, self._today(member_id))

    async def record_bounce(self, member_id: str) -> bool:
        """Count one bounce; pause outreach when the rate is above the threshold (S6).
        Returns True when outreach was paused."""
        await self._bump(member_id, _BOUNCED, NONE, self._today(member_id))
        sends, bounces = await self.bounce_counts(member_id)
        threshold = self._configs.get(member_id).caps.bounce_pause_rate
        rate = bounces / max(sends, self._min_sends)
        if rate <= threshold:
            return False
        detail = f"{bounces} bounce(s) in {sends} email(s) over {self._window_days} day(s)"
        await self._policy.pause(member_id, _M.OUTREACH, PauseReason.BOUNCE_THRESHOLD, detail)
        return True

    async def bounce_counts(self, member_id: str) -> tuple[int, int]:
        """(sends, bounces) over the bounce window (local days)."""
        zone = member_zone(self._configs.get(member_id))
        start = local_day(self._clock() - timedelta(days=self._window_days - 1), zone)
        stmt = (
            select(SignalCounterRow.signal, func.coalesce(func.sum(SignalCounterRow.count), 0))
            .where(
                SignalCounterRow.member_id == member_id,
                SignalCounterRow.signal.in_([_SENT, _BOUNCED]),
                SignalCounterRow.period >= start,
            )
            .group_by(SignalCounterRow.signal)
        )
        async with self._db.session() as session:
            totals = {str(s): int(c) for s, c in (await session.execute(stmt)).all()}
        return totals.get(_SENT, 0), totals.get(_BOUNCED, 0)

    # ------------------------------------------------------------------ R4 adapter failures

    async def record_adapter_result(
        self, member_id: str, adapter: str, *, ok: bool, portal: str = "unknown"
    ) -> bool:
        """Track consecutive failures of ``adapter``; at the configured count, mark it
        degraded (R4). A degraded adapter of a known ``portal`` holds only that portal's
        jobs (:meth:`degraded_portals`) and notifies once; one whose portal is unknown
        pauses all of apply (H7), as does the many-portal tier-2 adapter. Returns True when
        apply was paused."""
        if ok:
            await self._reset_failures(member_id, adapter)
            await self._set_status(adapter, portal, "ok", 0)
            return False
        failures = await self._bump(member_id, _ADAPTER_FAILS, adapter, NONE)
        limit = self._configs.get(member_id).caps.adapter_failures_before_pause
        if failures < limit:
            await self._set_status(adapter, portal, None, failures)
            return False
        await self._set_status(adapter, portal, "degraded", failures)
        detail = f"adapter {adapter!r} failed {failures} times in a row"
        if portal == _UNKNOWN_PORTAL or adapter in _MULTI_PORTAL_ADAPTERS:
            await self._policy.pause(member_id, _M.APPLY, PauseReason.ADAPTER_FAILURES, detail)
            return True
        if failures == limit:  # once per episode: later failures only extend the hold
            await self._policy.notify(
                Notification(
                    member_id=member_id,
                    kind=NotificationKind.PAUSED,
                    priority=Priority.HIGH,
                    title=f"SnoozeHire is holding {portal} jobs: {adapter} keeps failing",
                    body=(
                        f"{detail}. Other portals keep applying. One {portal} job is "
                        "still tried each apply run, and the hold lifts when one goes through."
                    ),
                    dedupe_key=f"adapter-hold:{member_id}:{adapter}:{self._clock().isoformat()}",
                )
            )
        return False

    async def _reset_failures(self, member_id: str, adapter: str) -> None:
        async with self._db.transaction() as session:
            await session.execute(
                update(SignalCounterRow)
                .where(
                    SignalCounterRow.member_id == member_id,
                    SignalCounterRow.signal == _ADAPTER_FAILS,
                    SignalCounterRow.subject == adapter,
                )
                .values(count=0, updated_at=self._clock())
                .execution_options(synchronize_session=False)
            )

    async def _set_status(
        self, adapter: str, portal: str, status: str | None, failures: int
    ) -> None:
        """Record adapter health for the R4 matrix. A failure report never downgrades
        "degraded" back to "ok" (reports can land out of order); only a success
        (``status="ok"``, ``failures=0``) resets it."""
        now = self._clock()
        table = cast("Table", AdapterStatusRow.__table__)
        values = {
            "name": adapter,
            "portal": portal,
            "version": "",
            "status": status or "ok",
            "consecutive_failures": failures,
            "updated_at": now,
        }
        changes: dict[str, object] = {"updated_at": now}
        if portal != _UNKNOWN_PORTAL:  # the first report may not have known it
            changes["portal"] = portal
        if status == "ok":
            changes.update(status="ok", consecutive_failures=0)
        else:
            changes["consecutive_failures"] = case(
                (AdapterStatusRow.consecutive_failures < failures, failures),
                else_=AdapterStatusRow.consecutive_failures,
            )
            if status is not None:
                changes["status"] = status
        async with self._db.transaction() as session:
            await session.execute(insert_ignore(self._db.dialect, table, values, ["name"]))
            await session.execute(
                update(AdapterStatusRow)
                .where(AdapterStatusRow.name == adapter)
                .values(changes)
                .execution_options(synchronize_session=False)
            )

    async def degraded_portals(self) -> frozenset[str]:
        """The known portals whose adapter is degraded: their jobs are held (R4)."""
        stmt = select(AdapterStatusRow.portal).where(
            AdapterStatusRow.status == "degraded",
            AdapterStatusRow.portal != _UNKNOWN_PORTAL,
            AdapterStatusRow.name.not_in(_MULTI_PORTAL_ADAPTERS),
        )
        async with self._db.session() as session:
            return frozenset(str(p) for p in (await session.execute(stmt)).scalars())

    async def adapter_status(self, adapter: str) -> str:
        """``"ok"``, ``"degraded"`` or ``"unknown"`` for the R4 status matrix."""
        async with self._db.session() as session:
            row = await session.get(AdapterStatusRow, adapter)
        return "unknown" if row is None else row.status

    # ------------------------------------------------------------------ T4, TM3

    async def budget_stop(self, member_id: str, module: ModuleName, detail: str) -> None:
        """Pause ``module`` until the member's next local midnight (T4, H7)."""
        zone = member_zone(self._configs.get(member_id))
        local = self._clock().astimezone(zone)
        until = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        await self._policy.pause(member_id, module, PauseReason.BUDGET_STOP, detail, until=until)

    async def token_invalid(self, member_id: str, detail: str = "") -> None:
        """Pause everything until the member pastes a working token (TM3, E6)."""
        text = detail or "the Claude Code token is invalid or expired; paste a new one"
        await self._policy.pause(member_id, None, PauseReason.TOKEN_INVALID, text)
