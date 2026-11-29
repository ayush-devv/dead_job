"""The kill switch, stored in the database so one command in any process stops every
module of every process immediately (H7).

``scope`` is ``"*"`` for the global switch or a member ID; the global switch stops
every member.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import cast

from sqlalchemy import Table, select, update

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.connectors import Notification, NotificationKind, Notifier, Priority
from snoozehire.contracts.policy import AuditEvent, AuditSink, KillSwitchState
from snoozehire.store.db import Database, insert_ignore
from snoozehire.store.models import ALL, KillSwitchRow

__all__ = ["SqlKillSwitch"]

_log = logging.getLogger(__name__)


class SqlKillSwitch:
    """A :class:`~snoozehire.contracts.policy.KillSwitch` backed by ``kill_switches``."""

    def __init__(
        self,
        db: Database,
        *,
        audit: AuditSink | None = None,
        notifier: Notifier | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._db = db
        self._audit = audit
        self._notifier = notifier
        self._clock = clock

    async def _set(
        self, member_id: str | None, *, engaged: bool, reason: str, actor: str
    ) -> KillSwitchState:
        scope = ALL if member_id is None else member_id
        now = self._clock()
        values = {
            "scope": scope,
            "member_id": member_id,
            "engaged": engaged,
            "reason": reason,
            "actor": actor,
            "changed_at": now,
        }
        table = cast("Table", KillSwitchRow.__table__)
        async with self._db.transaction() as session:
            await session.execute(insert_ignore(self._db.dialect, table, values, ["scope"]))
            await session.execute(
                update(KillSwitchRow)
                .where(KillSwitchRow.scope == scope)
                .values(engaged=engaged, reason=reason, actor=actor, changed_at=now)
                .execution_options(synchronize_session=False)
            )
        state = KillSwitchState(
            engaged=engaged, member_id=member_id, reason=reason, actor=actor, changed_at=now
        )
        await self._record(state)
        return state

    async def _record(self, state: KillSwitchState) -> None:
        action = "killswitch.engage" if state.engaged else "killswitch.release"
        if self._audit is not None:
            try:
                await self._audit.record(
                    AuditEvent(
                        member_id=state.member_id,
                        actor=state.actor,
                        action=action,
                        target=state.member_id or ALL,
                        outcome="engaged" if state.engaged else "released",
                        reason=state.reason,
                        at=state.changed_at,
                    )
                )
            except Exception:
                _log.exception("could not audit %s", action)
        if self._notifier is not None and state.member_id is not None and state.engaged:
            note = Notification(
                member_id=state.member_id,
                kind=NotificationKind.KILL_SWITCH,
                priority=Priority.HIGH,
                title="SnoozeHire stopped: kill switch engaged",
                body=state.reason or "Every module is stopped until the switch is released.",
                dedupe_key=f"kill:{state.member_id}:{state.changed_at.isoformat()}",
            )
            try:
                await self._notifier.notify(note)
            except Exception:
                _log.exception("could not notify about the kill switch")

    async def engage(self, *, member_id: str | None, reason: str, actor: str) -> KillSwitchState:
        """Engage globally (``member_id`` None) or for one member."""
        return await self._set(member_id, engaged=True, reason=reason, actor=actor)

    async def release(self, *, member_id: str | None, actor: str) -> KillSwitchState:
        """Release the switch at the same scope."""
        return await self._set(member_id, engaged=False, reason="", actor=actor)

    async def is_engaged(self, member_id: str) -> bool:
        """True when the global switch or ``member_id``'s switch is engaged."""
        stmt = select(KillSwitchRow.scope).where(
            KillSwitchRow.scope.in_([ALL, member_id]), KillSwitchRow.engaged.is_(True)
        )
        async with self._db.session() as session:
            return (await session.execute(stmt)).first() is not None

    async def state(self, member_id: str | None) -> KillSwitchState:
        """The switch at one scope (global when ``member_id`` is None)."""
        async with self._db.session() as session:
            row = await session.get(KillSwitchRow, ALL if member_id is None else member_id)
        if row is None:
            return KillSwitchState(engaged=False, member_id=member_id)
        return KillSwitchState(
            engaged=row.engaged,
            member_id=member_id,
            reason=row.reason,
            actor=row.actor,
            changed_at=row.changed_at,
        )
