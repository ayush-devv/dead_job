"""In-memory test doubles for the shared protocols.

Module builders can use these to test against the contracts before the real core
implementations exist (``from tests.contracts.fakes import InMemoryOpportunityStore``).
They are deliberately simple: one process, no persistence, and day-scoped budgets ignore
the calendar date. They are not production code.
"""

from __future__ import annotations

import itertools
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import AutonomyConfig
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import (
    AutonomyDisabled,
    BudgetExceeded,
    IdempotencyConflict,
    InvalidTransition,
    KillSwitchEngaged,
    ModulePaused,
    NotFound,
    PolicyRefused,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import (
    SUBMITTED_STATES,
    ApplyRoute,
    IdentityKey,
    JobPosting,
    LifecycleEvent,
    LifecycleState,
    Opportunity,
    ParkInfo,
    ScreeningDecision,
    SourceRef,
    UpsertResult,
    can_transition,
)
from snoozehire.contracts.policy import (
    AuditEvent,
    Authorization,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    KillSwitchState,
    ModuleName,
    PauseReason,
    PolicyDecision,
    PolicyRefusal,
    SelfNotice,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.contracts.resume import Answer, AnswerSource, ScreeningQuestion

__all__ = [
    "InMemoryAuditSink",
    "InMemoryKillSwitch",
    "InMemoryOpportunityStore",
    "InMemoryPolicy",
    "StaticAnswerProvider",
]


# --------------------------------------------------------------------------- store


class InMemoryOpportunityStore:
    """An :class:`~snoozehire.contracts.jobs.OpportunityStore` held in a dict."""

    def __init__(self) -> None:
        self._opps: dict[tuple[str, str], Opportunity] = {}
        self._events: dict[tuple[str, str], list[LifecycleEvent]] = {}
        self._ids = itertools.count(1)

    def _require(self, member_id: str, opportunity_id: str) -> Opportunity:
        opp = self._opps.get((member_id, opportunity_id))
        if opp is None:
            msg = f"no opportunity {opportunity_id!r} for member {member_id!r}"
            raise NotFound(msg)
        return opp

    def _save(self, opp: Opportunity) -> Opportunity:
        self._opps[(opp.member_id, opp.id)] = opp
        return opp

    async def get(self, member_id: str, opportunity_id: str) -> Opportunity | None:
        return self._opps.get((member_id, opportunity_id))

    async def find_by_identity(self, member_id: str, identity: IdentityKey) -> Opportunity | None:
        for (owner, _), opp in self._opps.items():
            if owner == member_id and opp.identity.matches(identity):
                return opp
        return None

    async def upsert_posting(self, member_id: str, posting: JobPosting) -> UpsertResult:
        identity = posting.identity()
        existing = await self.find_by_identity(member_id, identity)
        if existing is None:
            opp = Opportunity(
                id=f"opp-{next(self._ids)}",
                member_id=member_id,
                identity=identity,
                posting=posting,
            )
            self._events[(member_id, opp.id)] = []
            return UpsertResult(opportunity=self._save(opp), created=True)
        known = {(r.source, r.source_job_id, r.url) for r in existing.posting.source_refs}
        new_refs: list[SourceRef] = [
            r for r in posting.source_refs if (r.source, r.source_job_id, r.url) not in known
        ]
        if not new_refs:
            return UpsertResult(opportunity=existing, created=False)
        merged_posting = existing.posting.model_copy(
            update={"source_refs": [*existing.posting.source_refs, *new_refs]}
        )
        merged_identity = existing.identity.model_copy(
            update={
                "source_ids": existing.identity.source_ids | identity.source_ids,
                "requisition_id": existing.identity.requisition_id or identity.requisition_id,
            }
        )
        opp = existing.model_copy(update={"posting": merged_posting, "identity": merged_identity})
        return UpsertResult(opportunity=self._save(opp), created=False, merged_sources=True)

    async def list_for_member(
        self,
        member_id: str,
        *,
        states: Collection[LifecycleState] | None = None,
        parked: bool | None = None,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[Opportunity]:
        rows = [
            opp
            for (owner, _), opp in self._opps.items()
            if owner == member_id
            and (states is None or opp.state in states)
            and (parked is None or opp.is_parked == parked)
        ]
        rows.sort(key=lambda o: (o.created_at, o.id), reverse=not oldest_first)
        return rows[offset : offset + limit]

    async def transition(
        self,
        member_id: str,
        opportunity_id: str,
        to_state: LifecycleState,
        *,
        reason: str,
        actor: str,
        at: datetime | None = None,
    ) -> LifecycleEvent:
        opp = self._require(member_id, opportunity_id)
        if not can_transition(opp.state, to_state):
            raise InvalidTransition(opp.state, to_state)
        event = LifecycleEvent(
            member_id=member_id,
            opportunity_id=opportunity_id,
            from_state=opp.state,
            to_state=to_state,
            reason=reason,
            actor=actor,
            at=at or utc_now(),
        )
        update: dict[str, object] = {"state": to_state, "updated_at": event.at}
        if to_state in SUBMITTED_STATES and opp.applied_at is None:
            update["applied_at"] = event.at
        self._save(opp.model_copy(update=update))
        self._events.setdefault((member_id, opportunity_id), []).append(event)
        return event

    async def park(self, member_id: str, opportunity_id: str, info: ParkInfo) -> Opportunity:
        opp = self._require(member_id, opportunity_id)
        return self._save(opp.model_copy(update={"parked": info}))

    async def unpark(self, member_id: str, opportunity_id: str, *, resolution: str) -> Opportunity:
        opp = self._require(member_id, opportunity_id)
        return self._save(opp.model_copy(update={"parked": None, "next_action": resolution}))

    async def record_screening(
        self,
        member_id: str,
        opportunity_id: str,
        decision: ScreeningDecision,
        *,
        filled: JobPosting | None = None,
    ) -> Opportunity:
        opp = self._require(member_id, opportunity_id)
        if opp.state is not decision.outcome:
            await self.transition(
                member_id, opportunity_id, decision.outcome, reason="screening", actor="engine"
            )
        opp = self._require(member_id, opportunity_id)
        update: dict[str, object] = {"screening": decision}
        if filled is not None:
            blanks = ("description", "company_about", "salary", "posted_at", "requisition_id")
            update["posting"] = opp.posting.model_copy(
                update={
                    name: getattr(filled, name)
                    for name in blanks
                    if not getattr(opp.posting, name) and getattr(filled, name)
                }
            )
        if decision.park is not None:
            update["parked"] = decision.park
        return self._save(opp.model_copy(update=update))

    async def record_preparation(
        self,
        member_id: str,
        opportunity_id: str,
        *,
        ats_score: float,
        resume_sha256: str,
        fact_bank_version: int,
    ) -> Opportunity:
        opp = self._require(member_id, opportunity_id)
        update = {
            "ats_score": ats_score,
            "resume_sha256": resume_sha256,
            "fact_bank_version": fact_bank_version,
        }
        return self._save(Opportunity.model_validate({**opp.model_dump(), **update}))

    async def set_apply_route(
        self, member_id: str, opportunity_id: str, route: ApplyRoute
    ) -> Opportunity:
        opp = self._require(member_id, opportunity_id)
        posting = opp.posting.model_copy(update={"apply_route": route})
        return self._save(opp.model_copy(update={"posting": posting}))

    async def record_signal(
        self,
        member_id: str,
        opportunity_id: str,
        *,
        at: datetime,
        next_action: str | None = None,
    ) -> Opportunity:
        opp = self._require(member_id, opportunity_id)
        update: dict[str, object] = {"last_signal_at": at}
        if next_action is not None:
            update["next_action"] = next_action
        return self._save(opp.model_copy(update=update))

    async def history(self, member_id: str, opportunity_id: str) -> list[LifecycleEvent]:
        self._require(member_id, opportunity_id)
        return list(self._events.get((member_id, opportunity_id), []))


# --------------------------------------------------------------------------- policy


class InMemoryKillSwitch:
    """A :class:`~snoozehire.contracts.policy.KillSwitch` held in memory."""

    def __init__(self) -> None:
        self._states: dict[str | None, KillSwitchState] = {}

    async def engage(self, *, member_id: str | None, reason: str, actor: str) -> KillSwitchState:
        state = KillSwitchState(engaged=True, member_id=member_id, reason=reason, actor=actor)
        self._states[member_id] = state
        return state

    async def release(self, *, member_id: str | None, actor: str) -> KillSwitchState:
        state = KillSwitchState(engaged=False, member_id=member_id, actor=actor)
        self._states[member_id] = state
        return state

    async def is_engaged(self, member_id: str) -> bool:
        return any(s.engaged for key, s in self._states.items() if key is None or key == member_id)

    async def state(self, member_id: str | None) -> KillSwitchState:
        return self._states.get(member_id) or KillSwitchState(engaged=False, member_id=member_id)


_T7_TURNS_KNOWN = 15.0
_T7_TURNS_UNKNOWN = 40.0


class InMemoryPolicy:
    """A small :class:`~snoozehire.contracts.policy.PolicyService` for tests.

    ``limits`` caps any :class:`BudgetKind` (missing kinds are unlimited, except the T7
    turn budget which defaults to 15 known / 40 unknown). Counters are keyed by
    (member, kind, subject) and ignore the calendar date.
    """

    def __init__(
        self,
        *,
        limits: Mapping[BudgetKind, float] | None = None,
        autonomy: AutonomyConfig | None = None,
    ) -> None:
        self.limits: dict[BudgetKind, float] = dict(limits or {})
        self.autonomy = autonomy or AutonomyConfig()
        self.used: dict[tuple[str, BudgetKind, str | None], float] = {}
        self.keys: dict[str, SideEffectOutcome | None] = {}
        self.usage: dict[tuple[str, str], Usage] = {}
        self.budget_resets: list[tuple[str, str, str]] = []
        self.completed: list[tuple[Authorization, SideEffectOutcome]] = []
        self.performed: list[SideEffectRequest] = []
        self.grants: dict[str, Authorization] = {}
        """key value -> the authorization holding it (``authorization_for_key``)."""
        self._pauses: dict[tuple[str, ModuleName | None], PauseReason] = {}
        self._kill = InMemoryKillSwitch()
        self._auth_ids = itertools.count(1)

    @property
    def kill_switch(self) -> InMemoryKillSwitch:
        return self._kill

    async def _guard(self, member_id: str, module: ModuleName) -> None:
        if await self._kill.is_engaged(member_id):
            raise KillSwitchEngaged
        reason = await self.paused_reason(member_id, module)
        if reason is not None:
            raise ModulePaused(module.value, reason.value)

    def _check_budgets(self, member_id: str, charges: Sequence[BudgetCharge]) -> None:
        for charge in charges:
            limit = self.limits.get(charge.kind)
            if limit is None:
                continue
            used = self.used.get((member_id, charge.kind, charge.subject), 0.0)
            if used + charge.amount > limit:
                raise BudgetExceeded(charge.kind, limit=limit, used=used)

    def _apply(self, member_id: str, charges: Sequence[BudgetCharge], sign: float) -> None:
        for charge in charges:
            key = (member_id, charge.kind, charge.subject)
            self.used[key] = self.used.get(key, 0.0) + sign * charge.amount

    async def _evaluate(self, request: SideEffectRequest) -> None:
        # Like SqlPolicyService: a safety self-notice passes the kill switch and pauses
        # (H7); the own-address check needs the config, so only the real service has it.
        if request.self_notice is not SelfNotice.SAFETY:
            await self._guard(request.member_id, request.module)
        if request.dry_run:
            raise PolicyRefused(PolicyRefusal.DRY_RUN, "dry run: side effects are simulated")
        if request.autonomy is not None and not self.autonomy.allows(request.autonomy):
            raise AutonomyDisabled(request.autonomy)
        if request.idempotency_key is not None and request.idempotency_key.value in self.keys:
            raise IdempotencyConflict(request.idempotency_key.value)
        self._check_budgets(request.member_id, request.charges)

    async def check(self, request: SideEffectRequest) -> PolicyDecision:
        try:
            await self._evaluate(request)
        except SnoozeHireError as exc:
            return PolicyDecision(allowed=False, refusal=_refusal_for(exc), detail=str(exc))
        return PolicyDecision(allowed=True)

    async def authorize(self, request: SideEffectRequest) -> Authorization:
        await self._evaluate(request)
        self._apply(request.member_id, request.charges, 1.0)
        auth = Authorization(id=f"auth-{next(self._auth_ids)}", request=request)
        if request.idempotency_key is not None:
            self.keys[request.idempotency_key.value] = None
            self.grants[request.idempotency_key.value] = auth
        return auth

    async def complete(self, authorization: Authorization, outcome: SideEffectOutcome) -> None:
        request = authorization.request
        self.completed.append((authorization, outcome))
        if outcome is SideEffectOutcome.NOT_PERFORMED:
            self._apply(request.member_id, request.charges, -1.0)
            if request.idempotency_key is not None:
                self.keys.pop(request.idempotency_key.value, None)
                self.grants.pop(request.idempotency_key.value, None)
        elif request.idempotency_key is not None:
            self.keys[request.idempotency_key.value] = outcome

    async def record_performed(self, request: SideEffectRequest) -> bool:
        key = request.idempotency_key
        if key is None:
            msg = "record_performed needs an idempotency key (R1)"
            raise ValueError(msg)
        if key.value in self.keys:
            return False
        self._apply(request.member_id, request.charges, 1.0)
        self.keys[key.value] = SideEffectOutcome.DONE
        self.grants[key.value] = Authorization(id=f"auth-{next(self._auth_ids)}", request=request)
        self.performed.append(request)
        return True

    async def key_status(self, member_id: str, key: IdempotencyKey | str) -> str | None:
        value = key.value if isinstance(key, IdempotencyKey) else key
        # Key values are "<kind>:<member>:<digest>" (IdempotencyKey.value).
        if value not in self.keys or value.rsplit(":", 1)[0].split(":", 1)[-1] != member_id:
            return None
        outcome = self.keys[value]
        return "reserved" if outcome is None else outcome.value

    async def authorization_for_key(
        self, member_id: str, key: IdempotencyKey | str
    ) -> Authorization | None:
        value = key.value if isinstance(key, IdempotencyKey) else key
        auth = self.grants.get(value)
        return auth if auth is not None and auth.request.member_id == member_id else None

    async def charge(
        self, member_id: str, module: ModuleName, charges: Sequence[BudgetCharge]
    ) -> PolicyDecision:
        try:
            await self._guard(member_id, module)
            self._check_budgets(member_id, charges)
        except SnoozeHireError as exc:
            if isinstance(exc, BudgetExceeded) and exc.kind is BudgetKind.INPUT_TOKENS_PER_RUN:
                # Like SqlPolicyService: the T4 stop pauses the module itself (until the
                # member's next local midnight there; the fake never lifts it).
                await self.pause(member_id, module, PauseReason.BUDGET_STOP, str(exc))
            return PolicyDecision(allowed=False, refusal=_refusal_for(exc), detail=str(exc))
        self._apply(member_id, charges, 1.0)
        return PolicyDecision(allowed=True)

    async def record_usage(
        self, member_id: str, opportunity_id: str, usage: Usage, *, known_portal: bool
    ) -> PolicyDecision:
        key = (member_id, opportunity_id)
        total = self.usage.get(key, Usage()) + usage
        self.usage[key] = total
        default_turns = _T7_TURNS_KNOWN if known_portal else _T7_TURNS_UNKNOWN
        checks = (
            (BudgetKind.LLM_TURNS_PER_APPLICATION, float(total.turns), default_turns),
            (BudgetKind.INPUT_TOKENS_PER_APPLICATION, float(total.total_input_tokens), None),
            (BudgetKind.OUTPUT_TOKENS_PER_APPLICATION, float(total.output_tokens), None),
        )
        remaining: dict[BudgetKind, float] = {}
        for kind, used, default in checks:
            limit = self.limits.get(kind, default) if default is not None else self.limits.get(kind)
            if limit is None:
                continue
            remaining[kind] = max(0.0, limit - used)
            if used > limit:
                return PolicyDecision(
                    allowed=False,
                    refusal=PolicyRefusal.CAP_REACHED,
                    detail=f"{kind.value}: used {used:g} of {limit:g}",
                )
        return PolicyDecision(allowed=True, remaining=remaining)

    async def reset_application_budget(
        self, member_id: str, opportunity_id: str, *, actor: str
    ) -> None:
        self.usage.pop((member_id, opportunity_id), None)
        self.budget_resets.append((member_id, opportunity_id, actor))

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
        del detail, until, actor  # pauses here never lift by themselves
        self._pauses[(member_id, module)] = reason

    async def resume(self, member_id: str, module: ModuleName | None) -> None:
        self._pauses.pop((member_id, module), None)

    async def paused_reason(self, member_id: str, module: ModuleName) -> PauseReason | None:
        return self._pauses.get((member_id, module)) or self._pauses.get((member_id, None))


def _refusal_for(exc: SnoozeHireError) -> PolicyRefusal:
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


# --------------------------------------------------------------------------- answers, audit


class StaticAnswerProvider:
    """An :class:`~snoozehire.contracts.resume.AnswerProvider` backed by a dict of
    normalised question keys; unknown questions return None (park, BF11)."""

    def __init__(self, answers: Mapping[str, str]) -> None:
        self._answers = dict(answers)

    async def answer(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        del country
        key = question.key or question.text.strip().lower()
        value = self._answers.get(key)
        if value is None:
            return None
        return Answer(value=value, source=AnswerSource.STANDING_ANSWER, question_key=key)


class InMemoryAuditSink:
    """An :class:`~snoozehire.contracts.policy.AuditSink` that keeps events in a list."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def record(self, event: AuditEvent) -> None:
        self.events.append(event)
