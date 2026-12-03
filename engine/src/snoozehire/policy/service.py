"""The policy service: every side effect is authorised here (R1, H2, H4, H6, H7, S1, S6,
T4, T7, PR-6).

:meth:`SqlPolicyService.authorize` runs in **one transaction** that starts with the
member's write lock (:func:`~snoozehire.store.db.lock_member`), then checks, in order:

1. the kill switch (global or member);
2. a pause of the module (or of every module);
3. dry run (the request's flag, and the config's ``dry_run`` for submit and send, H4);
4. the run window (H10), for the modules in ``run_window_modules``;
5. the autonomy switch (H6), implied by the side effect when the request names none;
6. suppression of the email recipient (O6), and the allowlist when strict;
7. the idempotency key (R1), reserved under a primary key;
8. every budget charge, as conditional ``UPDATE``s that can never exceed the limit.

Any failure rolls everything back. :meth:`check` runs the same code and always rolls
back, so the dry check and the real authorisation can never disagree. Refunds in
:meth:`complete` use the persisted ledger rows of the authorisation, never the
caller's copy.

A **self-notice** (``SideEffectRequest.self_notice``, E6, H7) is a notification mailed to
the member's own address. It is granted only when ``recipient`` is the member's
configured ``mail.address``; it is not outreach, so the implied ``emails_per_day`` charge
(S6) and the ``outreach_send`` switch do not apply. A ``safety`` notice (kill switch,
pause, invalid token) also skips checks 1 and 2: the member must learn that everything
stopped. Its key is still reserved (7) and the grant audited.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import Table, case, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from snoozehire.config.paths import member_zone
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import ConfigProvider, SnoozeHireConfig
from snoozehire.contracts.connectors import Notification, NotificationKind, Notifier, Priority
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import (
    AutonomyDisabled,
    BudgetExceeded,
    IdempotencyConflict,
    KillSwitchEngaged,
    ModulePaused,
    NotFound,
    PolicyRefused,
    SnoozeHireError,
)
from snoozehire.contracts.policy import (
    AuditEvent,
    AuditSink,
    Authorization,
    BudgetCharge,
    BudgetKind,
    BudgetScope,
    IdempotencyKey,
    ModuleName,
    PauseReason,
    PolicyDecision,
    PolicyRefusal,
    SelfNotice,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.db import Database, insert_ignore, lock_member, rowcount
from snoozehire.store.models import (
    ALL,
    NONE,
    AuthorizationRow,
    BudgetCounterRow,
    BudgetLedgerRow,
    ContactRow,
    IdempotencyKeyRow,
    KillSwitchRow,
    PauseRow,
    SuppressionRow,
    UsageRecordRow,
)
from snoozehire.store.opportunities import new_id

from .budgets import AUTONOMY_FOR, ResolvedCharge, limit_for, local_day, resolve_charges
from .killswitch import SqlKillSwitch

__all__ = ["BudgetStatus", "SqlPolicyService", "refusal_for"]

_log = logging.getLogger(__name__)

_APPLICATION_KINDS = (
    BudgetKind.LLM_TURNS_PER_APPLICATION,
    BudgetKind.INPUT_TOKENS_PER_APPLICATION,
    BudgetKind.OUTPUT_TOKENS_PER_APPLICATION,
)
"""The per-application (T7) budgets a fresh start resets."""
_EPSILON = 1e-9
_DRY_RUN_KINDS = frozenset({SideEffectKind.SUBMIT_APPLICATION, SideEffectKind.SEND_EMAIL})
_KEY_RESERVED, _KEY_DONE, _KEY_UNCERTAIN = "reserved", "done", "uncertain"
_FINAL = {SideEffectOutcome.DONE, SideEffectOutcome.NOT_PERFORMED}


def refusal_for(exc: SnoozeHireError) -> PolicyRefusal:
    """Map a policy error to its :class:`PolicyRefusal` code (PR-6)."""
    if isinstance(exc, KillSwitchEngaged):
        return PolicyRefusal.KILL_SWITCH
    if isinstance(exc, ModulePaused):
        return PolicyRefusal.PAUSED
    if isinstance(exc, AutonomyDisabled):
        return PolicyRefusal.AUTONOMY_OFF
    if isinstance(exc, IdempotencyConflict):
        return PolicyRefusal.DUPLICATE
    if isinstance(exc, PolicyRefused):
        return exc.refusal
    return PolicyRefusal.CAP_REACHED


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    """One budget counter for the console and ``snoozehire policy budgets``."""

    kind: BudgetKind
    period: str
    subject: str
    used: float
    limit: float | None


class _Rollback(Exception):
    """Internal: abort a dry-check transaction."""


class SqlPolicyService:
    """Code-enforced policy on SQLAlchemy; implements
    :class:`~snoozehire.contracts.policy.PolicyService`.

    ``run_window_modules`` lists the modules held to ``config.run_window`` (default:
    apply only, since the inbox and follow-up schedules run during the day by default).
    ``strict_recipients`` refuses email to contacts that are not in the store and
    allowlisted (ADR-0006); suppression is always enforced for known contacts.
    """

    def __init__(
        self,
        db: Database,
        configs: ConfigProvider,
        *,
        audit: AuditSink | None = None,
        notifier: Notifier | None = None,
        clock: Callable[[], datetime] = utc_now,
        run_window_modules: Collection[ModuleName] = (ModuleName.APPLY,),
        strict_recipients: bool = False,
    ) -> None:
        self._db = db
        self._configs = configs
        self._audit = audit or SqlAuditSink(db)
        self._notifier = notifier
        self._clock = clock
        self._window_modules = frozenset(run_window_modules)
        self._strict_recipients = strict_recipients
        self._kill = SqlKillSwitch(db, audit=self._audit, notifier=notifier, clock=clock)

    @property
    def kill_switch(self) -> SqlKillSwitch:
        """The kill switch (H7)."""
        return self._kill

    # ------------------------------------------------------------------ audit, notify

    async def _record(self, event: AuditEvent) -> None:
        try:
            await self._audit.record(event)
        except Exception:
            _log.exception("could not write audit event %s", event.action)

    async def _notify(self, note: Notification) -> None:
        if self._notifier is None:
            return
        try:
            await self._notifier.notify(note)
        except Exception:
            _log.exception("could not send notification %s", note.kind.value)

    def _request_event(
        self, request: SideEffectRequest, action: str, outcome: str, reason: str = ""
    ) -> AuditEvent:
        details: dict[str, Any] = {"kind": request.kind.value, "module": request.module.value}
        if request.self_notice is not None:
            details["self_notice"] = request.self_notice.value
        if request.idempotency_key is not None:
            details["idempotency_key"] = request.idempotency_key.value
        if request.opportunity_id is not None:
            details["opportunity_id"] = request.opportunity_id
        return AuditEvent(
            member_id=request.member_id,
            actor="engine",
            action=action,
            target=request.opportunity_id or request.kind.value,
            outcome=outcome,
            reason=reason or request.reason,
            details=details,
            at=self._clock(),
        )

    # ------------------------------------------------------------------ guards

    async def _guard(
        self, session: AsyncSession, member_id: str, module: ModuleName, now: datetime
    ) -> None:
        kill = select(KillSwitchRow.reason).where(
            KillSwitchRow.scope.in_([ALL, member_id]), KillSwitchRow.engaged.is_(True)
        )
        engaged = (await session.execute(kill)).first()
        if engaged is not None:
            raise KillSwitchEngaged(engaged[0])
        reason = await self._paused(session, member_id, module, now)
        if reason is not None:
            raise ModulePaused(module.value, reason.value)

    async def _paused(
        self, session: AsyncSession, member_id: str, module: ModuleName, now: datetime
    ) -> PauseReason | None:
        stmt = select(PauseRow).where(
            PauseRow.member_id == member_id, PauseRow.module.in_([module.value, ALL])
        )
        active = [
            row
            for row in (await session.execute(stmt)).scalars()
            if row.until is None or row.until > now
        ]
        active.sort(key=lambda r: r.module == ALL)  # module-specific first
        return PauseReason(active[0].reason) if active else None

    async def _recipient(self, session: AsyncSession, request: SideEffectRequest) -> None:
        """Suppression (always) and allowlist (when strict) checks of a send (O6).

        The address comes from ``request.recipient`` when the caller sets it, else from
        the contact named by an ``IdempotencyKey.for_email`` key."""
        key = request.idempotency_key
        if request.kind is not SideEffectKind.SEND_EMAIL or key is None:
            return
        address = (request.recipient or "").strip().lower() or None
        if address is not None:
            stmt = select(ContactRow).where(
                ContactRow.member_id == request.member_id,
                func.lower(ContactRow.email) == address,
            )
        elif len(key.parts) >= 2 and key.parts[0] == "contact":
            stmt = select(ContactRow).where(
                ContactRow.member_id == request.member_id, ContactRow.id == key.parts[1]
            )
        else:
            return
        contact = (await session.execute(stmt)).scalars().first()
        if contact is None and address is None:
            if self._strict_recipients:
                raise PolicyRefused(PolicyRefusal.NOT_ALLOWLISTED, "unknown contact")
            return
        address = address or (contact.email.strip().lower() if contact is not None else "")
        domain = address.rsplit("@", 1)[-1]
        candidates = [address, domain, f"@{domain}"]
        suppressed = select(SuppressionRow.id).where(
            SuppressionRow.member_id == request.member_id, SuppressionRow.address.in_(candidates)
        )
        if (await session.execute(suppressed)).first() is not None:
            raise PolicyRefused(PolicyRefusal.SUPPRESSED, "the recipient opted out")
        if self._strict_recipients and (contact is None or not contact.allowlisted):
            raise PolicyRefused(PolicyRefusal.NOT_ALLOWLISTED, "contact is not allowlisted")

    @staticmethod
    def _check_own_address(request: SideEffectRequest, config: SnoozeHireConfig) -> None:
        """A self-notice may only go to the member's own configured address (E6, H7)."""
        own = str(config.mail.address or "").strip().lower()
        if not own or (request.recipient or "").strip().lower() != own:
            raise PolicyRefused(
                PolicyRefusal.NOT_ALLOWLISTED,
                "a self-notification goes only to the member's own mail address",
            )

    async def _evaluate(
        self,
        session: AsyncSession,
        request: SideEffectRequest,
        config: SnoozeHireConfig,
        now: datetime,
    ) -> None:
        notice = request.self_notice
        if notice is not None:
            self._check_own_address(request, config)
        if notice is not SelfNotice.SAFETY:
            await self._guard(session, request.member_id, request.module, now)
        if request.dry_run:
            raise PolicyRefused(PolicyRefusal.DRY_RUN, "dry run: side effects are simulated")
        if config.dry_run and request.kind in _DRY_RUN_KINDS:
            raise PolicyRefused(PolicyRefusal.DRY_RUN, "dry-run mode is on in the config (H4)")
        window = config.run_window
        if (
            window is not None
            and request.module in self._window_modules
            and not window.contains(now)
        ):
            raise PolicyRefused(
                PolicyRefusal.OUTSIDE_RUN_WINDOW,
                f"outside the run window {window.start:%H:%M}-{window.end:%H:%M} {window.timezone}",
            )
        # A self-notice is not outreach: the outreach_send switch does not hold it.
        implied = request.autonomy or AUTONOMY_FOR.get(request.kind)
        action = None if notice is not None else implied
        if action is not None and not config.autonomy.allows(action):
            raise AutonomyDisabled(action)
        await self._recipient(session, request)

    # ------------------------------------------------------------------ keys, budgets

    async def _reserve_key(
        self,
        session: AsyncSession,
        request: SideEffectRequest,
        authorization_id: str,
        now: datetime,
    ) -> None:
        key = request.idempotency_key
        if key is None:
            return
        existing = await session.get(IdempotencyKeyRow, key.value)
        if existing is not None:
            raise IdempotencyConflict(key.value)
        session.add(
            IdempotencyKeyRow(
                key=key.value,
                member_id=request.member_id,
                kind=request.kind.value,
                status=_KEY_RESERVED,
                authorization_id=authorization_id,
                opportunity_id=request.opportunity_id,
                created_at=now,
            )
        )
        await session.flush()

    def _counter_filter(self, member_id: str, charge: ResolvedCharge) -> tuple[Any, ...]:
        return (
            BudgetCounterRow.member_id == member_id,
            BudgetCounterRow.kind == charge.kind.value,
            BudgetCounterRow.period == charge.period,
            BudgetCounterRow.subject == charge.subject,
        )

    async def _ensure_counter(
        self, session: AsyncSession, member_id: str, charge: ResolvedCharge, now: datetime
    ) -> None:
        table = cast("Table", BudgetCounterRow.__table__)
        values = {
            "member_id": member_id,
            "kind": charge.kind.value,
            "period": charge.period,
            "subject": charge.subject,
            "used": 0.0,
            "window_start": now if charge.scope is BudgetScope.COMPANY else None,
            "updated_at": now,
        }
        await session.execute(
            insert_ignore(
                self._db.dialect, table, values, ["member_id", "kind", "period", "subject"]
            )
        )

    async def _reset_company_window(
        self,
        session: AsyncSession,
        member_id: str,
        charge: ResolvedCharge,
        config: SnoozeHireConfig,
        now: datetime,
    ) -> None:
        """A8: the per-company counter restarts once the cooldown period has passed."""
        cutoff = now - timedelta(days=max(1, config.caps.reapply_cooldown_days))
        await session.execute(
            update(BudgetCounterRow)
            .where(*self._counter_filter(member_id, charge))
            .where(
                (BudgetCounterRow.window_start.is_(None)) | (BudgetCounterRow.window_start < cutoff)
            )
            .values(used=0.0, window_start=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )

    async def _used(self, session: AsyncSession, member_id: str, charge: ResolvedCharge) -> float:
        stmt = select(BudgetCounterRow.used).where(*self._counter_filter(member_id, charge))
        value = (await session.execute(stmt)).scalar_one_or_none()
        return float(value or 0.0)

    async def _apply_charges(
        self,
        session: AsyncSession,
        member_id: str,
        charges: Sequence[ResolvedCharge],
        config: SnoozeHireConfig,
        now: datetime,
        authorization_id: str | None,
        *,
        known_portal: bool | None = None,
        enforce_limits: bool = True,
    ) -> dict[BudgetKind, float]:
        """Charge every budget or raise :class:`BudgetExceeded` (caller rolls back).

        ``enforce_limits=False`` records charges for actions that already happened."""
        remaining: dict[BudgetKind, float] = {}
        for charge in charges:
            await self._ensure_counter(session, member_id, charge, now)
            if charge.scope is BudgetScope.COMPANY:
                await self._reset_company_window(session, member_id, charge, config, now)
            limit = limit_for(
                config, charge.kind, known_portal=known_portal, subject=charge.subject
            )
            stmt = (
                update(BudgetCounterRow)
                .where(*self._counter_filter(member_id, charge))
                .values(used=BudgetCounterRow.used + charge.amount, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if limit is not None and enforce_limits:
                stmt = stmt.where(BudgetCounterRow.used + charge.amount <= limit + _EPSILON)
            if rowcount(await session.execute(stmt)) != 1:
                used = await self._used(session, member_id, charge)
                assert limit is not None  # noqa: S101 - only a limited update can miss
                raise BudgetExceeded(charge.kind, limit=limit, used=used, detail=charge.subject)
            session.add(
                BudgetLedgerRow(
                    member_id=member_id,
                    authorization_id=authorization_id,
                    kind=charge.kind.value,
                    period=charge.period,
                    subject=charge.subject,
                    amount=charge.amount,
                    at=now,
                )
            )
            if limit is not None:
                used = await self._used(session, member_id, charge)
                remaining[charge.kind] = max(0.0, limit - used)
        await session.flush()
        return remaining

    def _resolve(
        self,
        charges: Sequence[BudgetCharge],
        *,
        side_effect: SideEffectKind | None,
        opportunity_id: str | None,
        config: SnoozeHireConfig,
        now: datetime,
    ) -> list[ResolvedCharge]:
        return resolve_charges(
            charges,
            side_effect=side_effect,
            opportunity_id=opportunity_id,
            now=now,
            zone=member_zone(config),
        )

    # ------------------------------------------------------------------ authorize

    async def _authorize_in(
        self,
        session: AsyncSession,
        request: SideEffectRequest,
        config: SnoozeHireConfig,
        now: datetime,
        authorization_id: str,
    ) -> dict[BudgetKind, float]:
        await lock_member(session, request.member_id)
        await self._evaluate(session, request, config, now)
        charges = self._resolve(
            request.charges,
            # A self-notice is not charged against the outreach email cap (S6).
            side_effect=None if request.self_notice is not None else request.kind,
            opportunity_id=request.opportunity_id,
            config=config,
            now=now,
        )
        await self._reserve_key(session, request, authorization_id, now)
        return await self._apply_charges(
            session, request.member_id, charges, config, now, authorization_id
        )

    async def check(self, request: SideEffectRequest) -> PolicyDecision:
        """Report whether ``request`` would be allowed now; nothing is consumed."""
        config = self._configs.get(request.member_id)
        now = self._clock()
        remaining: dict[BudgetKind, float] = {}
        try:
            async with self._db.transaction() as session:
                remaining = await self._authorize_in(session, request, config, now, "check")
                raise _Rollback
        except _Rollback:
            return PolicyDecision(allowed=True, remaining=remaining)
        except SnoozeHireError as exc:
            return PolicyDecision(allowed=False, refusal=refusal_for(exc), detail=str(exc))

    async def authorize(self, request: SideEffectRequest) -> Authorization:
        """Atomically check everything, charge the budgets and reserve the key.

        Raises the specific :mod:`~snoozehire.contracts.errors` error on refusal; a
        refusal is audited and leaves nothing behind.
        """
        config = self._configs.get(request.member_id)
        now = self._clock()
        authorization_id = new_id("auth")
        try:
            async with self._db.transaction() as session:
                await self._authorize_in(session, request, config, now, authorization_id)
                session.add(
                    AuthorizationRow(
                        id=authorization_id,
                        member_id=request.member_id,
                        kind=request.kind.value,
                        module=request.module.value,
                        opportunity_id=request.opportunity_id,
                        idempotency_key=(
                            request.idempotency_key.value if request.idempotency_key else None
                        ),
                        request=request.model_dump(mode="json"),
                        granted_at=now,
                    )
                )
        except SnoozeHireError as exc:
            refusal = refusal_for(exc)
            await self._record(
                self._request_event(request, "policy.refuse", refusal.value, str(exc))
            )
            await self._after_refusal(request.member_id, request.module, exc)
            raise
        await self._record(self._request_event(request, "policy.authorize", "granted"))
        return Authorization(id=authorization_id, request=request, granted_at=now)

    async def _after_refusal(
        self, member_id: str, module: ModuleName, exc: SnoozeHireError
    ) -> None:
        """T4/H7: hitting the per-run token budget pauses the module until tomorrow."""
        if isinstance(exc, BudgetExceeded) and exc.kind is BudgetKind.INPUT_TOKENS_PER_RUN:
            try:
                await self.pause(
                    member_id,
                    module,
                    PauseReason.BUDGET_STOP,
                    str(exc),
                    until=self._next_local_midnight(member_id),
                )
            except Exception:  # the original refusal must always reach the caller
                _log.exception("could not pause %s after the budget stop", module.value)

    def _next_local_midnight(self, member_id: str) -> datetime:
        zone = member_zone(self._configs.get(member_id))
        local = self._clock().astimezone(zone)
        tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return tomorrow

    # ------------------------------------------------------------------ performed (BF2)

    async def record_performed(self, request: SideEffectRequest) -> bool:
        """Consume the key of a side effect that already happened (BF2 backstop, R1).

        No guard applies (kill switch, pause, autonomy, dry run, window, caps): the
        action is done, so the key is used and the budgets count it, even over their
        limit. Returns False when the key was already reserved or used."""
        key = request.idempotency_key
        if key is None:
            msg = "record_performed needs an idempotency key (R1)"
            raise ValueError(msg)
        config = self._configs.get(request.member_id)
        now = self._clock()
        authorization_id = new_id("auth")
        async with self._db.transaction() as session:
            await lock_member(session, request.member_id)
            if await session.get(IdempotencyKeyRow, key.value) is not None:
                return False
            session.add(
                IdempotencyKeyRow(
                    key=key.value,
                    member_id=request.member_id,
                    kind=request.kind.value,
                    status=_KEY_DONE,
                    authorization_id=authorization_id,
                    opportunity_id=request.opportunity_id,
                    created_at=now,
                    completed_at=now,
                )
            )
            charges = self._resolve(
                request.charges,
                side_effect=request.kind,
                opportunity_id=request.opportunity_id,
                config=config,
                now=now,
            )
            await self._apply_charges(
                session,
                request.member_id,
                charges,
                config,
                now,
                authorization_id,
                enforce_limits=False,
            )
            session.add(
                AuthorizationRow(
                    id=authorization_id,
                    member_id=request.member_id,
                    kind=request.kind.value,
                    module=request.module.value,
                    opportunity_id=request.opportunity_id,
                    idempotency_key=key.value,
                    request=request.model_dump(mode="json"),
                    granted_at=now,
                    outcome=SideEffectOutcome.DONE.value,
                    completed_at=now,
                )
            )
        await self._record(self._request_event(request, "policy.record_performed", "done"))
        return True

    # ------------------------------------------------------------------ complete

    async def complete(self, authorization: Authorization, outcome: SideEffectOutcome) -> None:
        """Record how the side effect ended. DONE and UNCERTAIN keep the key consumed;
        NOT_PERFORMED releases it and refunds exactly what was charged. Completing twice
        with the same outcome is a no-op; an UNCERTAIN result may later be resolved."""
        request = authorization.request
        now = self._clock()
        async with self._db.transaction() as session:
            await lock_member(session, request.member_id)
            row = await session.get(AuthorizationRow, authorization.id)
            if row is None or row.member_id != request.member_id:
                msg = f"unknown authorization {authorization.id!r}"
                raise NotFound(msg)
            stored_key = row.idempotency_key
            given_key = request.idempotency_key.value if request.idempotency_key else None
            if stored_key != given_key or row.kind != request.kind.value:
                msg = "authorization does not match the stored grant"
                raise NotFound(msg)
            previous = SideEffectOutcome(row.outcome) if row.outcome else None
            if previous is outcome:
                return
            if previous in _FINAL:
                msg = f"authorization {authorization.id} already ended as {previous}"
                raise ValueError(msg)
            await self._finish_key(session, stored_key, outcome, now)
            if outcome is SideEffectOutcome.NOT_PERFORMED:
                await self._refund(session, request.member_id, authorization.id, now)
            row.outcome, row.completed_at = outcome.value, now
        await self._record(self._request_event(request, "policy.complete", outcome.value))

    async def _finish_key(
        self, session: AsyncSession, key: str | None, outcome: SideEffectOutcome, now: datetime
    ) -> None:
        if key is None:
            return
        if outcome is SideEffectOutcome.NOT_PERFORMED:
            await session.execute(delete(IdempotencyKeyRow).where(IdempotencyKeyRow.key == key))
            return
        status = _KEY_DONE if outcome is SideEffectOutcome.DONE else _KEY_UNCERTAIN
        await session.execute(
            update(IdempotencyKeyRow)
            .where(IdempotencyKeyRow.key == key)
            .values(status=status, completed_at=now)
            .execution_options(synchronize_session=False)
        )

    async def _refund(
        self, session: AsyncSession, member_id: str, authorization_id: str, now: datetime
    ) -> None:
        stmt = select(BudgetLedgerRow).where(
            BudgetLedgerRow.member_id == member_id,
            BudgetLedgerRow.authorization_id == authorization_id,
            BudgetLedgerRow.refunded.is_(False),
        )
        for entry in (await session.execute(stmt)).scalars().all():
            new_used = case(
                (BudgetCounterRow.used - entry.amount < 0, 0.0),
                else_=BudgetCounterRow.used - entry.amount,
            )
            await session.execute(
                update(BudgetCounterRow)
                .where(
                    BudgetCounterRow.member_id == member_id,
                    BudgetCounterRow.kind == entry.kind,
                    BudgetCounterRow.period == entry.period,
                    BudgetCounterRow.subject == entry.subject,
                )
                .values(used=new_used, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            entry.refunded = True

    async def key_status(self, member_id: str, key: IdempotencyKey | str) -> str | None:
        """``"reserved"``, ``"done"``, ``"uncertain"`` or None for an unused key (H3)."""
        value = key.value if isinstance(key, IdempotencyKey) else key
        async with self._db.session() as session:
            row = await session.get(IdempotencyKeyRow, value)
        return None if row is None or row.member_id != member_id else row.status

    async def authorization_for_key(
        self, member_id: str, key: IdempotencyKey | str
    ) -> Authorization | None:
        """Rebuild the grant that holds ``key``, so a run that restarted after a crash
        (H3) can finish it with :meth:`complete` once its BF2 re-check knows the outcome."""
        value = key.value if isinstance(key, IdempotencyKey) else key
        async with self._db.session() as session:
            key_row = await session.get(IdempotencyKeyRow, value)
            if key_row is None or key_row.member_id != member_id:
                return None
            row = await session.get(AuthorizationRow, key_row.authorization_id)
        if row is None or row.member_id != member_id:
            return None
        request = SideEffectRequest.model_validate(row.request)
        return Authorization(id=row.id, request=request, granted_at=row.granted_at)

    # ------------------------------------------------------------------ charge, usage

    async def charge(
        self, member_id: str, module: ModuleName, charges: Sequence[BudgetCharge]
    ) -> PolicyDecision:
        """Charge non-keyed actions, e.g. LinkedIn page actions (S1) or run tokens (T4).
        Refuses without charging when stopped, paused or over any budget."""
        config = self._configs.get(member_id)
        now = self._clock()
        try:
            resolved = self._resolve(
                charges, side_effect=None, opportunity_id=None, config=config, now=now
            )
            async with self._db.transaction() as session:
                await lock_member(session, member_id)
                await self._guard(session, member_id, module, now)
                remaining = await self._apply_charges(
                    session, member_id, resolved, config, now, None
                )
        except SnoozeHireError as exc:
            refusal = refusal_for(exc)
            await self._record(
                AuditEvent(
                    member_id=member_id,
                    actor="engine",
                    action="policy.charge",
                    target=module.value,
                    outcome=refusal.value,
                    reason=str(exc),
                    details={"kinds": [c.kind.value for c in charges]},
                    at=now,
                )
            )
            await self._after_refusal(member_id, module, exc)
            return PolicyDecision(allowed=False, refusal=refusal, detail=str(exc))
        return PolicyDecision(allowed=True, remaining=remaining)

    async def record_usage(
        self,
        member_id: str,
        opportunity_id: str,
        usage: Usage,
        *,
        known_portal: bool,
    ) -> PolicyDecision:
        """Add model usage to the opportunity's T7 budget. Usage that already happened
        is always recorded; a refusal means the job must be parked (T7). ``Usage()``
        is a read-only probe: nothing is written, the current decision is returned."""
        config = self._configs.get(member_id)
        now = self._clock()
        amounts = {
            BudgetKind.LLM_TURNS_PER_APPLICATION: float(usage.turns),
            BudgetKind.INPUT_TOKENS_PER_APPLICATION: float(usage.total_input_tokens),
            BudgetKind.OUTPUT_TOKENS_PER_APPLICATION: float(usage.output_tokens),
        }
        probe = usage == Usage()
        over: list[str] = []
        async with self._db.transaction() as session:
            await lock_member(session, member_id)
            if not probe:
                session.add(
                    UsageRecordRow(
                        member_id=member_id,
                        opportunity_id=opportunity_id,
                        turns=usage.turns,
                        input_tokens=usage.input_tokens,
                        output_tokens=usage.output_tokens,
                        cache_read_input_tokens=usage.cache_read_input_tokens,
                        cache_creation_input_tokens=usage.cache_creation_input_tokens,
                        cost_usd=usage.cost_usd,
                        duration_ms=usage.duration_ms,
                        at=now,
                    )
                )
            remaining: dict[BudgetKind, float] = {}
            for kind, amount in amounts.items():
                charge = ResolvedCharge(kind, BudgetScope.APPLICATION, NONE, opportunity_id, amount)
                await self._ensure_counter(session, member_id, charge, now)
                if amount > 0:
                    await session.execute(
                        update(BudgetCounterRow)
                        .where(*self._counter_filter(member_id, charge))
                        .values(used=BudgetCounterRow.used + amount, updated_at=now)
                        .execution_options(synchronize_session=False)
                    )
                used = await self._used(session, member_id, charge)
                limit = limit_for(config, kind, known_portal=known_portal)
                if limit is not None:
                    remaining[kind] = max(0.0, limit - used)
                    if used > limit:
                        over.append(f"{kind.value}: used {used:g} of {limit:g}")
        if not over:
            return PolicyDecision(allowed=True, remaining=remaining)
        detail = "; ".join(over)
        await self._record(
            AuditEvent(
                member_id=member_id,
                actor="engine",
                action="policy.usage",
                target=opportunity_id,
                outcome=PolicyRefusal.CAP_REACHED.value,
                reason=detail,
                details={"known_portal": known_portal},
                at=now,
            )
        )
        return PolicyDecision(allowed=False, refusal=PolicyRefusal.CAP_REACHED, detail=detail)

    async def reset_application_budget(
        self, member_id: str, opportunity_id: str, *, actor: str
    ) -> None:
        """See :class:`~snoozehire.contracts.policy.PolicyService`: the job's
        per-application counters go back to zero; the usage records stay."""
        now = self._clock()
        async with self._db.transaction() as session:
            await lock_member(session, member_id)
            for kind in _APPLICATION_KINDS:
                charge = ResolvedCharge(kind, BudgetScope.APPLICATION, NONE, opportunity_id, 0.0)
                await session.execute(
                    update(BudgetCounterRow)
                    .where(*self._counter_filter(member_id, charge))
                    .values(used=0.0, updated_at=now)
                    .execution_options(synchronize_session=False)
                )
        await self._record(
            AuditEvent(
                member_id=member_id,
                actor=actor,
                action="policy.budget.reset",
                target=opportunity_id,
                reason="fresh per-application budget (T7)",
                at=now,
            )
        )

    async def usage_for(self, member_id: str, opportunity_id: str | None = None) -> Usage:
        """Summed model usage of the member (or of one opportunity), for T4 reports."""
        cols = (
            func.coalesce(func.sum(UsageRecordRow.input_tokens), 0),
            func.coalesce(func.sum(UsageRecordRow.output_tokens), 0),
            func.coalesce(func.sum(UsageRecordRow.cache_read_input_tokens), 0),
            func.coalesce(func.sum(UsageRecordRow.cache_creation_input_tokens), 0),
            func.coalesce(func.sum(UsageRecordRow.turns), 0),
            func.coalesce(func.sum(UsageRecordRow.cost_usd), 0.0),
            func.coalesce(func.sum(UsageRecordRow.duration_ms), 0),
        )
        stmt = select(*cols).where(UsageRecordRow.member_id == member_id)
        if opportunity_id is not None:
            stmt = stmt.where(UsageRecordRow.opportunity_id == opportunity_id)
        async with self._db.session() as session:
            row = (await session.execute(stmt)).one()
        return Usage(
            input_tokens=int(row[0]),
            output_tokens=int(row[1]),
            cache_read_input_tokens=int(row[2]),
            cache_creation_input_tokens=int(row[3]),
            turns=int(row[4]),
            cost_usd=float(row[5]),
            duration_ms=int(row[6]),
        )

    async def budget_status(self, member_id: str) -> list[BudgetStatus]:
        """Today's DAY counters and every other counter of the member, with limits."""
        config = self._configs.get(member_id)
        day = local_day(self._clock(), member_zone(config))
        stmt = (
            select(BudgetCounterRow)
            .where(BudgetCounterRow.member_id == member_id)
            .where((BudgetCounterRow.period == day) | (BudgetCounterRow.period == NONE))
            .order_by(BudgetCounterRow.kind, BudgetCounterRow.subject)
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [
            BudgetStatus(
                kind=BudgetKind(r.kind),
                period=r.period,
                subject=r.subject,
                used=r.used,
                limit=limit_for(config, BudgetKind(r.kind), subject=r.subject),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------ pause, resume

    async def pause(
        self,
        member_id: str,
        module: ModuleName | None,
        reason: PauseReason,
        detail: str = "",
        *,
        until: datetime | None = None,
        actor: str = "engine",
    ) -> None:
        """Pause one module (or all, ``module`` None) for a member, audit it and notify
        (H7, E6). ``until`` makes the pause lift itself (used by the budget stop).

        Each pause *episode* is notified once: pausing again while the same pause is
        still active is deduplicated, but a pause after a resume, after an expired
        ``until`` or for a new reason starts a new episode (its own ``created_at``) and is
        notified again. The channels turn the dedupe key into a permanent idempotency
        key, so it must name the episode, not just the reason."""
        scope = ALL if module is None else module.value
        now = self._clock()
        table = cast("Table", PauseRow.__table__)
        values = {
            "member_id": member_id,
            "module": scope,
            "reason": reason.value,
            "detail": detail,
            "until": until,
            "created_at": now,
        }
        where = (PauseRow.member_id == member_id, PauseRow.module == scope)
        async with self._db.transaction() as session:
            await lock_member(session, member_id)
            previous = (await session.execute(select(PauseRow).where(*where))).scalars().first()
            ongoing = (
                previous is not None
                and previous.reason == reason.value
                and (previous.until is None or previous.until > now)
            )
            started = previous.created_at if previous is not None and ongoing else now
            episode = started.astimezone(UTC).isoformat()
            await session.execute(
                insert_ignore(self._db.dialect, table, values, ["member_id", "module"])
            )
            await session.execute(
                update(PauseRow)
                .where(*where)
                .values(reason=reason.value, detail=detail, until=until, created_at=started)
                .execution_options(synchronize_session=False)
            )
        await self._record(
            AuditEvent(
                member_id=member_id,
                actor=actor,
                action="policy.pause",
                target=scope,
                outcome=reason.value,
                reason=detail,
                details={"until": until.isoformat() if until else None},
                at=now,
            )
        )
        what = "every module" if module is None else module.value
        await self._notify(
            Notification(
                member_id=member_id,
                kind=NotificationKind.TOKEN_INVALID
                if reason is PauseReason.TOKEN_INVALID
                else NotificationKind.PAUSED,
                priority=Priority.HIGH,
                title=f"SnoozeHire paused {what}: {reason.value.replace('_', ' ')}",
                body=detail[:4000],
                dedupe_key=f"pause:{member_id}:{scope}:{reason.value}:{episode}",
            )
        )

    async def notify(self, note: Notification) -> None:
        """Send one alert to the member (E6); a channel failure is logged, never raised."""
        await self._notify(note)

    async def resume(self, member_id: str, module: ModuleName | None) -> None:
        """Lift the pause of ``module`` (``None``: the all-modules pause)."""
        scope = ALL if module is None else module.value
        async with self._db.transaction() as session:
            await session.execute(
                delete(PauseRow).where(PauseRow.member_id == member_id, PauseRow.module == scope)
            )
        await self._record(
            AuditEvent(
                member_id=member_id,
                actor="engine",
                action="policy.resume",
                target=scope,
                outcome="resumed",
                at=self._clock(),
            )
        )

    async def resume_everything(self, member_id: str) -> None:
        """Lift every pause of the member (module-specific ones included)."""
        async with self._db.transaction() as session:
            await session.execute(delete(PauseRow).where(PauseRow.member_id == member_id))
        await self._record(
            AuditEvent(
                member_id=member_id,
                actor="engine",
                action="policy.resume",
                target=ALL,
                outcome="resumed_all",
                at=self._clock(),
            )
        )

    async def paused_reason(self, member_id: str, module: ModuleName) -> PauseReason | None:
        """Why ``module`` is paused for ``member_id`` (expired pauses ignored), or None."""
        async with self._db.session() as session:
            return await self._paused(session, member_id, module, self._clock())

    async def pauses(self, member_id: str) -> dict[str, PauseReason]:
        """Active pauses of the member: ``{module or "*": reason}``."""
        now = self._clock()
        async with self._db.session() as session:
            stmt = select(PauseRow).where(PauseRow.member_id == member_id)
            rows = (await session.execute(stmt)).scalars().all()
        return {r.module: PauseReason(r.reason) for r in rows if r.until is None or r.until > now}
