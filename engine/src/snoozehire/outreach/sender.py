"""The one gated way to send an outreach email (O4, O5, O7, S3, S6, R1, H4, H6, H7,
M4, ADR-0006).

:class:`OutreachSender` is used by both the engine pipeline and the ``send_email`` MCP
tool handler, so every send passes the same checks, in this order:

1. **Allowlist** (S3, M4): the contact belongs to the member, is attached to the
   opportunity, has a *verified* address (catch-all is unverified, O1) and passed the
   genuineness check (O2), unless the member approved it explicitly.
2. **Suppression** (O6): opted-out and bounced addresses are never emailed again.
3. **Sequence** (O5, O7): sequence 0 is the first email, sequence 1 the single
   follow-up, allowed only after the first email went out, got no reply, and is due.
4. **Sent-log check** (R1): the deterministic Message-ID is looked up first; an email
   already sent returns ``duplicate`` without touching SMTP.
5. **Single-run lock and spacing** (O4): one sender per member at a time, 45-90 s apart.
6. **Policy** (rule 3): kill switch, pauses (incl. the bounce auto-pause, S6),
   autonomy, dry run, the daily email cap and the contacts-per-company cap, and the
   idempotency key reservation, all inside :meth:`PolicyService.authorize`.
7. **Delivery**: every connector result is classified with
   :func:`~snoozehire.mail.connector.send_outcome`. Only a provable failure (``failed``,
   not ``uncertain:``) is retried, once, with the same Message-ID. An uncertain result
   or a connector exception is never retried and never recorded as sent (R1). Then
   :meth:`PolicyService.complete` with ``done`` / ``not_performed`` / ``uncertain``.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from filelock import FileLock, Timeout
from pydantic import Field

from snoozehire.contracts._base import ContractModel, utc_now
from snoozehire.contracts.connectors import (
    MailConnector,
    OutgoingEmail,
    SendResult,
    deterministic_message_id,
)
from snoozehire.contracts.errors import (
    AutonomyDisabled,
    BudgetExceeded,
    IdempotencyConflict,
    InvalidTransition,
    KillSwitchEngaged,
    ModulePaused,
    PolicyRefused,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import (
    POST_SUBMIT_STATES,
    TERMINAL_STATES,
    LifecycleState,
    OpportunityStore,
)
from snoozehire.contracts.policy import (
    AuditEvent,
    AuditSink,
    Authorization,
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PolicyRefusal,
    PolicyService,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.contracts.tools import SendEmailOutput, SendStatus
from snoozehire.mail.connector import send_outcome

from .models import Contact, MessageStatus, OutreachMessage
from .settings import OutreachSettings
from .store import OutreachStore

__all__ = [
    "Clock",
    "OutreachSender",
    "SendLockBusy",
    "SendRequest",
    "Sleeper",
]

type Clock = Callable[[], datetime]
"""Returns the current aware UTC time (injected so tests control time)."""

type Sleeper = Callable[[float], Awaitable[None]]
"""Waits the given number of seconds (injected so tests never really sleep)."""

_FIRST_SEQUENCE_STATES = frozenset({LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED})


class SendLockBusy(SnoozeHireError):
    """Another outreach run of the same member is sending right now (O4 single-run lock)."""

    code = "send_lock_busy"


class SendRequest(ContractModel):
    """One email the engine (or a granted model run) wants sent to a contact."""

    member_id: str = Field(min_length=1)
    opportunity_id: str = Field(min_length=1)
    contact_id: str = Field(min_length=1)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20_000)
    follow_up: bool = False
    attachments: list[str] = Field(default_factory=list[str])
    actor: str = "engine"
    reason: str = ""


class _Refusal(Exception):
    """A pre-policy refusal: the send is not attempted."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class _Plan:
    contact: Contact
    sequence: int
    in_reply_to: str | None


class OutreachSender:
    """Sends outreach email through the policy layer, exactly once per key (R1)."""

    def __init__(
        self,
        *,
        policy: PolicyService,
        store: OutreachStore,
        mail: MailConnector,
        settings: OutreachSettings,
        opportunities: OpportunityStore | None = None,
        audit: AuditSink | None = None,
        clock: Clock = utc_now,
        sleeper: Sleeper = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._policy = policy
        self._store = store
        self._mail = mail
        self._settings = settings
        self._opportunities = opportunities
        self._audit_sink = audit
        self._clock = clock
        self._sleep = sleeper
        self._rng = rng or random.Random()  # noqa: S311 - send-spacing jitter, not crypto
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def settings(self) -> OutreachSettings:
        """The settings this sender applies."""
        return self._settings

    def key_for(self, member_id: str, contact_id: str, sequence: int) -> IdempotencyKey:
        """The idempotency key of one email of this campaign (O7)."""
        return IdempotencyKey.for_email(member_id, contact_id, self._settings.campaign, sequence)

    def message_id_for(self, key: IdempotencyKey) -> str:
        """The deterministic Message-ID of the email with ``key`` (ADR-0006)."""
        return deterministic_message_id(key, self._settings.sender_domain)

    # ------------------------------------------------------------------ public

    async def send(self, request: SendRequest) -> SendEmailOutput:
        """Send one email if every check passes; never raises for refusals."""
        member = request.member_id
        key = self.key_for(member, request.contact_id, 1 if request.follow_up else 0)
        message_id = self.message_id_for(key)
        # The sent log answers first: an email that already went out is a duplicate,
        # whatever else changed since (R1). A row still ``sending`` may be a concurrent
        # send in flight, so the re-check under the send lock decides it.
        existing = await self._store.get_message(member, key.value)
        in_flight = existing is not None and existing.status is MessageStatus.SENDING
        blocked = None if in_flight else _sent_log_verdict(existing)
        if blocked is not None:
            return await self._finish(request, message_id, *blocked)
        try:
            plan = await self._plan(request)
        except _Refusal as refusal:
            # The sent log still answers first: a concurrent send may have gone out
            # meanwhile and moved the opportunity on (so "wrong state" here), which is a
            # duplicate; a row left ``sending`` by a crash stays uncertain (R1).
            late = _sent_log_verdict(await self._store.get_message(member, key.value))
            if late is not None:
                return await self._finish(request, message_id, *late)
            return await self._finish(
                request, None, SendStatus.REFUSED, refusal.code, refusal.detail
            )
        try:
            async with self._send_lock(member):
                # Re-check under the lock: a concurrent run may have sent it meanwhile.
                existing = await self._store.get_message(member, key.value)
                blocked = _sent_log_verdict(existing)
                if blocked is not None:
                    return await self._finish(request, message_id, *blocked)
                await self._space(member)
                return await self._authorize_and_deliver(request, plan, key, message_id, existing)
        except SendLockBusy as busy:
            return await self._finish(
                request, message_id, SendStatus.REFUSED, "send_lock_busy", busy.message
            )

    # ------------------------------------------------------------------ checks

    async def _plan(self, request: SendRequest) -> _Plan:
        settings = self._settings
        if not settings.enabled:
            raise _Refusal("disabled", "outreach is disabled in the config")
        contact = await self._store.get_contact(request.member_id, request.contact_id)
        if contact is None or contact.member_id != request.member_id:
            raise _Refusal(PolicyRefusal.NOT_ALLOWLISTED.value, "unknown contact for this member")
        if not contact.allowlisted_for(request.opportunity_id):
            raise _Refusal(
                PolicyRefusal.NOT_ALLOWLISTED.value,
                "the contact is not on this opportunity's allowlist",
            )
        if not (contact.verified or contact.member_approved):
            status = contact.verification.status.value if contact.verification else "unchecked"
            raise _Refusal(
                PolicyRefusal.NOT_ALLOWLISTED.value, f"the address is not verified ({status})"
            )
        if settings.require_genuineness and not (contact.genuine or contact.member_approved):
            raise _Refusal(
                PolicyRefusal.NOT_ALLOWLISTED.value, "the contact failed the genuineness check (O2)"
            )
        suppression = await self._store.suppression_for(request.member_id, contact.email)
        if suppression is not None:
            raise _Refusal(
                PolicyRefusal.SUPPRESSED.value, f"the address is suppressed ({suppression.reason})"
            )
        await self._check_opportunity(request)
        if not request.follow_up:
            return _Plan(contact=contact, sequence=0, in_reply_to=None)
        return await self._plan_follow_up(request, contact)

    async def _check_opportunity(self, request: SendRequest) -> None:
        if self._opportunities is None:
            return
        opp = await self._opportunities.get(request.member_id, request.opportunity_id)
        if opp is None:
            raise _Refusal("unknown_opportunity", "no such opportunity for this member")
        if request.follow_up:
            if opp.state not in POST_SUBMIT_STATES or opp.state in TERMINAL_STATES:
                raise _Refusal("wrong_state", f"no follow-up in state {opp.state.value}")
            return
        if opp.state not in _FIRST_SEQUENCE_STATES:
            raise _Refusal("wrong_state", f"cannot email in state {opp.state.value}")
        if opp.is_parked:
            raise _Refusal("parked", "the opportunity is parked for the member")

    async def _plan_follow_up(self, request: SendRequest, contact: Contact) -> _Plan:
        if not self._settings.send_follow_up:
            raise _Refusal("follow_up_disabled", "follow-ups are disabled in the config")
        first_key = self.key_for(request.member_id, contact.id, 0)
        first = await self._store.get_message(request.member_id, first_key.value)
        if first is None or first.status is not MessageStatus.SENT:
            raise _Refusal("no_first_email", "the first email was not sent, so no follow-up")
        if first.replied:
            raise _Refusal("replied", "the contact already replied; no follow-up (O5)")
        if not first.follow_up_due(self._clock()):
            raise _Refusal("not_due", "the follow-up is not due yet (O5)")
        return _Plan(contact=contact, sequence=1, in_reply_to=first.message_id)

    async def _space(self, member_id: str) -> None:
        last = await self._store.last_sent_at(member_id)
        if last is None:
            return
        gap = self._rng.uniform(self._settings.spacing_min_s, self._settings.spacing_max_s)
        wait = (last + timedelta(seconds=gap) - self._clock()).total_seconds()
        if wait > 0:
            await self._sleep(wait)

    @asynccontextmanager
    async def _send_lock(self, member_id: str) -> AsyncGenerator[None]:
        lock = self._locks.setdefault(member_id, asyncio.Lock())
        async with lock:
            if self._settings.lock_dir is None:
                yield
                return
            self._settings.lock_dir.mkdir(parents=True, exist_ok=True)
            file_lock = FileLock(self._settings.lock_dir / f"outreach-send-{member_id}.lock")
            try:
                file_lock.acquire(timeout=0)
            except Timeout as exc:
                msg = "another outreach run is sending for this member; nothing was sent"
                raise SendLockBusy(msg) from exc
            try:
                yield
            finally:
                file_lock.release()

    # ------------------------------------------------------------------ side effect

    async def _authorize_and_deliver(
        self,
        request: SendRequest,
        plan: _Plan,
        key: IdempotencyKey,
        message_id: str,
        existing: OutreachMessage | None,
    ) -> SendEmailOutput:
        now = self._clock()
        message = OutreachMessage(
            member_id=request.member_id,
            contact_id=plan.contact.id,
            opportunity_id=request.opportunity_id,
            campaign=self._settings.campaign,
            sequence=plan.sequence,
            idempotency_key=key.value,
            message_id=message_id,
            to=plan.contact.email,
            subject=request.subject,
            body_text=request.body,
            attachments=list(request.attachments),
            in_reply_to=plan.in_reply_to,
            status=MessageStatus.DRAFT,
            attempts=existing.attempts if existing else 0,
            created_at=existing.created_at if existing else now,
        )
        charges = [BudgetCharge(kind=BudgetKind.EMAILS_PER_DAY)]
        if plan.sequence == 0:
            charges.append(
                BudgetCharge(kind=BudgetKind.CONTACTS_PER_COMPANY, subject=plan.contact.company_key)
            )
        side_effect = SideEffectRequest(
            kind=SideEffectKind.SEND_EMAIL,
            member_id=request.member_id,
            module=ModuleName.OUTREACH,
            opportunity_id=request.opportunity_id,
            idempotency_key=key,
            charges=charges,
            autonomy=AutonomyAction.OUTREACH_SEND,
            dry_run=self._settings.dry_run,
            reason=request.reason or f"outreach email seq {plan.sequence}",
            recipient=plan.contact.email,
        )
        try:
            auth = await self._policy.authorize(side_effect)
        except PolicyRefused as exc:
            if exc.refusal is PolicyRefusal.DRY_RUN:
                await self._store.save_message(
                    message.model_copy(
                        update={"status": MessageStatus.DRY_RUN, "detail": "dry run"}
                    )
                )
                return await self._finish(
                    request, message_id, SendStatus.DRY_RUN, "dry_run", "dry run: nothing was sent"
                )
            return await self._finish(
                request, message_id, SendStatus.REFUSED, exc.refusal.value, exc.detail
            )
        except IdempotencyConflict:
            return await self._finish(
                request, message_id, SendStatus.DUPLICATE, "duplicate", "already sent (key used)"
            )
        except (KillSwitchEngaged, ModulePaused, AutonomyDisabled, BudgetExceeded) as exc:
            return await self._finish(
                request, message_id, SendStatus.REFUSED, _refusal_code(exc), exc.message
            )
        return await self._deliver(request, auth, message)

    async def _deliver(
        self, request: SendRequest, auth: Authorization, message: OutreachMessage
    ) -> SendEmailOutput:
        assert auth.request.idempotency_key is not None  # noqa: S101 - set by _authorize_and_deliver
        message = message.model_copy(
            update={"status": MessageStatus.SENDING, "attempts": message.attempts + 1}
        )
        outcome = SideEffectOutcome.UNCERTAIN
        try:
            await self._store.save_message(message)
            outgoing = OutgoingEmail(
                member_id=request.member_id,
                to=message.to,
                subject=message.subject,
                body_text=message.body_text,
                message_id=message.message_id,
                idempotency_key=auth.request.idempotency_key,
                opportunity_id=request.opportunity_id,
                contact_id=message.contact_id,
                in_reply_to=message.in_reply_to,
                attachments=list(message.attachments),
            )
            result, error = await self._attempt(outgoing)
            status, outcome, message = self._settle(message, result, error)
            await self._store.save_message(message)
        finally:
            await self._policy.complete(auth, outcome)
        if status is SendStatus.SENT:
            await self._record_lifecycle(request, message)
        return await self._finish(request, message.message_id, status, status.value, message.detail)

    async def _attempt(self, outgoing: OutgoingEmail) -> tuple[SendResult | None, str]:
        """Send; retry once with the same Message-ID only after a *provable* failure
        (ADR-0006). An uncertain result or an exception is never retried blindly: the
        mail may have gone out. Returns the last result, or None and the error type."""
        result: SendResult | None = None
        for _ in range(2):
            try:
                result = await self._mail.send(outgoing)
            except Exception as exc:
                return None, type(exc).__name__  # never the message: it may echo server data
            provably_not_sent = (
                result.status is SendStatus.FAILED
                and send_outcome(result) is SideEffectOutcome.NOT_PERFORMED
            )
            if not provably_not_sent:
                break
        return result, ""

    def _settle(
        self, message: OutreachMessage, result: SendResult | None, error: str
    ) -> tuple[SendStatus, SideEffectOutcome, OutreachMessage]:
        now = self._clock()
        if result is None:
            detail = f"uncertain after a connector error ({error}); not retried automatically"
            updated = message.model_copy(
                update={"status": MessageStatus.UNCERTAIN, "detail": detail}
            )
            return SendStatus.FAILED, SideEffectOutcome.UNCERTAIN, updated
        outcome = send_outcome(result)
        if outcome is SideEffectOutcome.UNCERTAIN:
            # The connector cannot tell whether it went out (lost answer after DATA, or a
            # pending sent-log entry): never "sent", no follow-up, no lifecycle move (R1).
            detail = "uncertain: the send could not be confirmed; not retried automatically"
            updated = message.model_copy(
                update={"status": MessageStatus.UNCERTAIN, "detail": detail}
            )
            return SendStatus.FAILED, SideEffectOutcome.UNCERTAIN, updated
        if outcome is SideEffectOutcome.DONE:
            sent_at = result.sent_at or now
            due = (
                sent_at + timedelta(days=self._settings.follow_up_days)
                if message.sequence == 0 and self._settings.send_follow_up
                else None
            )
            detail = "sent" if result.status is SendStatus.SENT else "already sent (connector log)"
            updated = message.model_copy(
                update={
                    "status": MessageStatus.SENT,
                    "sent_at": sent_at,
                    "follow_up_due_at": due,
                    "detail": detail,
                }
            )
            return SendStatus.SENT, SideEffectOutcome.DONE, updated
        if result.status is SendStatus.DRY_RUN:
            updated = message.model_copy(
                update={"status": MessageStatus.DRY_RUN, "detail": "connector dry run"}
            )
            return SendStatus.DRY_RUN, SideEffectOutcome.NOT_PERFORMED, updated
        reason = result.detail or "send failed"
        updated = message.model_copy(
            update={"status": MessageStatus.FAILED, "detail": f"failed after a retry: {reason}"}
        )
        return SendStatus.FAILED, SideEffectOutcome.NOT_PERFORMED, updated

    async def _record_lifecycle(self, request: SendRequest, message: OutreachMessage) -> None:
        """An "email me" application counts as submitted once its first email is sent."""
        if self._opportunities is None or message.sequence != 0:
            return
        member, opp_id = request.member_id, request.opportunity_id
        opp = await self._opportunities.get(member, opp_id)
        if opp is None:
            return
        with suppress(InvalidTransition):
            if opp.state is LifecycleState.SCREENED_ELIGIBLE:
                await self._opportunities.transition(
                    member,
                    opp_id,
                    LifecycleState.PREPARED,
                    reason="outreach drafted",
                    actor="engine",
                )
                opp = await self._opportunities.get(member, opp_id)
            if opp is not None and opp.state is LifecycleState.PREPARED:
                await self._opportunities.transition(
                    member,
                    opp_id,
                    LifecycleState.SUBMITTED,
                    reason=f"outreach email sent ({message.message_id})",
                    actor="engine",
                )

    async def _finish(
        self,
        request: SendRequest,
        message_id: str | None,
        status: SendStatus,
        code: str,
        detail: str,
    ) -> SendEmailOutput:
        if self._audit_sink is not None:
            await self._audit_sink.record(
                AuditEvent(
                    member_id=request.member_id,
                    actor=request.actor,
                    action="send_email",
                    target=request.contact_id,
                    outcome=status.value,
                    reason=f"{code}: {detail}" if code != status.value else detail,
                    details={
                        "opportunity_id": request.opportunity_id,
                        "follow_up": request.follow_up,
                        "campaign": self._settings.campaign,
                        "message_id": message_id,
                    },
                )
            )
        text = detail if code == status.value else f"{code}: {detail}"
        return SendEmailOutput(status=status, message_id=message_id, detail=text)


def _sent_log_verdict(existing: OutreachMessage | None) -> tuple[SendStatus, str, str] | None:
    """Decide from the sent log alone, before any lock or policy call (R1)."""
    if existing is None or existing.status in {MessageStatus.DRAFT, MessageStatus.DRY_RUN}:
        return None
    if existing.status is MessageStatus.SENT:
        return SendStatus.DUPLICATE, "duplicate", "already in the sent log"
    if existing.status in {MessageStatus.SENDING, MessageStatus.UNCERTAIN}:
        return (
            SendStatus.REFUSED,
            "uncertain",
            "a previous attempt may have gone out; check before any retry",
        )
    if existing.status is MessageStatus.BOUNCED:
        return SendStatus.REFUSED, "bounced", "this email bounced; the address is suppressed"
    return SendStatus.REFUSED, "failed", "the last send failed after a retry; needs review"


def _refusal_code(exc: SnoozeHireError) -> str:
    if isinstance(exc, KillSwitchEngaged):
        return PolicyRefusal.KILL_SWITCH.value
    if isinstance(exc, ModulePaused):
        return PolicyRefusal.PAUSED.value
    if isinstance(exc, AutonomyDisabled):
        return PolicyRefusal.AUTONOMY_OFF.value
    return PolicyRefusal.CAP_REACHED.value
