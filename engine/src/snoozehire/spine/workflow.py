"""The per-opportunity job workflow (E1, E2, R1, R3, H3, H4, H6, H7, H9, H10, BF2, C5-C10,
T7, ADR-0001, ADR-0003).

It is plain async code behind a :class:`~snoozehire.spine.steps.StepRunner`, so the
same logic runs on DBOS (durable) or inline (tests, fallback). Every step re-reads the
stored state first: steps are at-least-once, and the engine's state is the source of
truth (ADR-0001 design rule 1).

``plan``
    Kill switch and pause (H7), run window (H10), opportunity state: skip when
    already submitted (R1) or parked (waits for the member), park an unconfirmed
    submit for a re-check (BF2), dry-check the submit against the policy layer (daily
    cap S1, autonomy H6) before any model token is spent.
``load_inputs`` / ``jd_extract`` / ``ats_round_N`` / ``ats_render`` / ``mark_prepared``
    Only when the opportunity is not yet prepared: fact bank and profile, JD
    extraction, the ATS loop (C5-C7), provenance saved (C10), ``-> prepared``.
    A resumed job that is already prepared skips all of this (H9).
``apply``
    Re-checks state, builds the :class:`ApplyJob` (pinned hosts, idempotency key,
    the chosen resume) and runs the apply executor (tier 1 or tier 2).
``record``
    Moves the lifecycle from the engine-observed outcome: ``submitted``,
    ``submitted_unplanned``, ``unknown`` (+ park for a re-check), parked, closed.

Every model step goes through a :class:`MeteredDriver` (T7) whose guard re-checks the
kill switch and pause before each step. The submit itself is authorised by the policy
layer inside the browser's ``submit_application`` (idempotency key, caps, kill switch).
"""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import cast

from pydantic import BaseModel, ConfigDict, Field

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.connectors import Notification, NotificationKind, Priority
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import (
    FailureKind,
    KillSwitchEngaged,
    ModulePaused,
    Parked,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import (
    POST_SUBMIT_STATES,
    ApplyRouteKind,
    LifecycleState,
    Opportunity,
    ParkInfo,
    ParkReason,
    can_transition,
)
from snoozehire.contracts.policy import (
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PauseReason,
    PolicyRefusal,
    SideEffectKind,
    SideEffectRequest,
)
from snoozehire.contracts.resume import (
    ContactInfo,
    FactBank,
    JdExtraction,
    LoopStopReason,
    Provenance,
)
from snoozehire.driver.claude_code import TOKEN_INVALID
from snoozehire.driver.metered import MeteredDriver

from .apply import allowed_hosts
from .ats_loop import AtsLoop, AtsLoopFailed, AtsLoopInput
from .services import JobServices
from .steps import InlineStepRunner, JsonDict, RetryLater, SkipJob, StepRunner, run_guarded
from .windows import window_open

__all__ = ["JobRunReport", "JobRunStatus", "JobWorkflow"]

_log = logging.getLogger(__name__)
_ACTOR = "engine"


class JobRunStatus(StrEnum):
    """How one workflow run of one opportunity ended."""

    SUBMITTED = "submitted"
    SUBMITTED_UNPLANNED = "submitted_unplanned"
    UNKNOWN = "unknown"
    READY = "ready"
    """Dry run: prepared and filled, not submitted (H4)."""
    PARKED = "parked"
    CLOSED = "closed"
    FAILED = "failed"
    """Transient failure; the job stays as it was and a later run retries (BF9)."""
    STOPPED = "stopped"
    """Kill switch or pause: nothing more was done (H7)."""
    DEFERRED = "deferred"
    """Outside the run window or the daily cap is reached; try again later."""
    SKIPPED = "skipped"
    """Nothing to do: already submitted, waiting on the member, or not eligible."""


class JobRunReport(BaseModel):
    """The result of one job workflow run (H5 run report rows)."""

    model_config = ConfigDict(extra="forbid")

    member_id: MemberId
    opportunity_id: OpportunityId
    status: JobRunStatus
    detail: str = ""
    state: LifecycleState | None = None
    park_reason: ParkReason | None = None
    ats_score: float | None = None
    iterations: int = 0
    stop_reason: LoopStopReason | None = None
    usage: Usage = Field(default_factory=Usage)


class _Action(StrEnum):
    STOP = "stop"
    PARK = "park"
    PREPARE = "prepare"
    APPLY = "apply"


class _Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: _Action
    status: JobRunStatus = JobRunStatus.SKIPPED
    detail: str = ""
    park: ParkInfo | None = None
    known_portal: bool = False
    dry_run: bool = False
    hold_for_approval: bool = False
    config: SnoozeHireConfig | None = None
    """The member's config as read when the run started, so replays see the same."""


class _Inputs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fact_bank: FactBank
    contact: ContactInfo


def _dump(model: BaseModel) -> JsonDict:
    return cast("JsonDict", model.model_dump(mode="json"))


def _stop(status: JobRunStatus, detail: str) -> JsonDict:
    return _dump(_Plan(action=_Action.STOP, status=status, detail=detail))


class JobWorkflow:
    """Runs one opportunity from eligible to submitted (or parked) (E2)."""

    def __init__(self, services: JobServices) -> None:
        self._s = services

    # ------------------------------------------------------------------ entry point

    async def run(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        steps: StepRunner | None = None,
        run_id: str | None = None,
    ) -> JobRunReport:
        """Run the workflow once; never raises for engine errors (they become a report).

        ``run_id`` names the scheduled run this job belongs to; its model input tokens
        are also charged to that run's budget (T4)."""
        runner = steps or InlineStepRunner()
        metered: MeteredDriver | None = None
        try:
            plan = _Plan.model_validate(
                await run_guarded(runner, "plan", lambda: self._plan(member_id, opportunity_id))
            )
            if plan.action is _Action.STOP:
                return self._report(member_id, opportunity_id, plan.status, plan.detail)
            if plan.action is _Action.PARK and plan.park is not None:
                return await self._park(runner, member_id, opportunity_id, plan.park)
            config = plan.config or self._s.config.get(member_id)
            metered = self._metered(member_id, opportunity_id, config, plan.known_portal, run_id)
            provenance: Provenance | None = None
            if plan.action is _Action.PREPARE:
                provenance = await self._prepare(runner, member_id, opportunity_id, config, metered)
            outcome = ApplyOutcome.model_validate(
                await run_guarded(
                    runner,
                    "apply",
                    lambda: self._apply(member_id, opportunity_id, config, metered, plan),
                )
            )
            report = JobRunReport.model_validate(
                await run_guarded(
                    runner,
                    "record",
                    lambda: self._record(member_id, opportunity_id, outcome, plan, provenance),
                )
            )
            return report.model_copy(update={"usage": metered.used})
        except (KillSwitchEngaged, ModulePaused) as exc:
            return self._report(member_id, opportunity_id, JobRunStatus.STOPPED, exc.message)
        except AtsLoopFailed as exc:
            report = await self._park(runner, member_id, opportunity_id, exc.info)
            return report.model_copy(
                update={"stop_reason": exc.stop_reason, "iterations": len(exc.iterations)}
            )
        except Parked as exc:
            return await self._park(runner, member_id, opportunity_id, exc.info)
        except SkipJob as exc:
            return self._report(member_id, opportunity_id, JobRunStatus.SKIPPED, exc.message)
        except RetryLater as exc:
            return self._report(
                member_id, opportunity_id, JobRunStatus.FAILED, exc.message, metered
            )

    # ------------------------------------------------------------------ guards

    async def _ensure_running(self, member_id: MemberId) -> None:
        policy = self._s.policy
        if await policy.kill_switch.is_engaged(member_id):
            msg = "the kill switch is engaged"
            raise KillSwitchEngaged(msg)
        reason = await policy.paused_reason(member_id, ModuleName.APPLY)
        if reason is not None:
            raise ModulePaused(ModuleName.APPLY.value, reason.value)

    def _metered(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        config: SnoozeHireConfig,
        known_portal: bool,
        run_id: str | None,
    ) -> MeteredDriver:
        return MeteredDriver(
            self._s.driver,
            self._s.policy,
            member_id=member_id,
            opportunity_id=opportunity_id,
            budgets=config.budgets,
            known_portal=known_portal,
            guard=lambda: self._ensure_running(member_id),
            run_id=run_id,
        )

    async def _load(self, member_id: MemberId, opportunity_id: OpportunityId) -> Opportunity:
        opp = await self._s.store.get(member_id, opportunity_id)
        if opp is None:
            msg = f"no opportunity {opportunity_id} for this member"
            raise SkipJob(msg)
        return opp

    # ------------------------------------------------------------------ plan

    async def _plan(self, member_id: MemberId, opportunity_id: OpportunityId) -> JsonDict:
        await self._ensure_running(member_id)
        config = self._s.config.get(member_id)
        if not window_open(config, self._s.clock()):
            return _stop(JobRunStatus.DEFERRED, "outside the member's run window (H10)")
        opp = await self._load(member_id, opportunity_id)
        if opp.parked is not None:
            return _stop(
                JobRunStatus.SKIPPED, f"parked ({opp.parked.reason.value}); waiting for the member"
            )
        if opp.state in POST_SUBMIT_STATES:
            return _stop(JobRunStatus.SKIPPED, f"already {opp.state.value} (R1)")
        if opp.state is LifecycleState.UNKNOWN:
            park = ParkInfo(
                reason=ParkReason.UNCONFIRMED_SUBMIT,
                detail="a submit was not confirmed; check the portal before any retry (BF2)",
                action="check whether the application went through",
                step="apply",
            )
            return _dump(_Plan(action=_Action.PARK, park=park))
        if opp.state not in {LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED}:
            return _stop(JobRunStatus.SKIPPED, f"not eligible ({opp.state.value})")
        route = opp.posting.apply_route
        if route.kind is ApplyRouteKind.EMAIL:
            return _stop(JobRunStatus.SKIPPED, "applies by email: handled by outreach")
        if route.kind in {ApplyRouteKind.LINKEDIN_DM, ApplyRouteKind.COMMENT}:
            park = ParkInfo(
                reason=ParkReason.DM_OR_COMMENT,
                detail="the post asks for a DM or a comment (D3)",
                action="reply on LinkedIn yourself",
            )
            return _dump(_Plan(action=_Action.PARK, park=park))
        if not route.url:
            park = ParkInfo(
                reason=ParkReason.OTHER, detail="no apply link", action="find the apply link"
            )
            return _dump(_Plan(action=_Action.PARK, park=park))

        hold = False
        decision = await self._s.policy.check(self._submit_request(member_id, opportunity_id))
        if not decision.allowed:
            refusal = decision.refusal
            if refusal in {PolicyRefusal.KILL_SWITCH, PolicyRefusal.PAUSED}:
                return _stop(JobRunStatus.STOPPED, decision.detail)
            if refusal is PolicyRefusal.DUPLICATE:
                return _stop(
                    JobRunStatus.SKIPPED, "already submitted: the idempotency key is used (R1)"
                )
            if refusal is PolicyRefusal.AUTONOMY_OFF:
                hold = True  # prepare and fill, then wait for the member's approval (H6)
            elif refusal is PolicyRefusal.DRY_RUN and config.dry_run:
                pass  # H4: do everything except the submit (the plan carries dry_run)
            else:
                return _stop(
                    JobRunStatus.DEFERRED, decision.detail or (refusal.value if refusal else "")
                )

        known_portal = self._s.apply.known_portal(opp.posting)
        budget = await self._s.policy.record_usage(
            member_id, opportunity_id, Usage(), known_portal=known_portal
        )
        if not budget.allowed:  # T7: a refused budget means park the job
            park = ParkInfo(
                reason=ParkReason.BUDGET_EXCEEDED,
                detail=f"the application's model budget is used up (T7): {budget.detail}",
                action="raise the budget or apply by hand",
                step="prepare",
            )
            return _dump(_Plan(action=_Action.PARK, park=park))
        prepared = False
        if opp.state is LifecycleState.PREPARED:
            prepared = await self._s.provenance.get(member_id, opportunity_id) is not None
        return _dump(
            _Plan(
                action=_Action.APPLY if prepared else _Action.PREPARE,
                known_portal=known_portal,
                dry_run=config.dry_run,
                hold_for_approval=hold,
                config=config,
            )
        )

    def _submit_request(
        self, member_id: MemberId, opportunity_id: OpportunityId
    ) -> SideEffectRequest:
        return SideEffectRequest(
            kind=SideEffectKind.SUBMIT_APPLICATION,
            member_id=member_id,
            module=ModuleName.APPLY,
            opportunity_id=opportunity_id,
            idempotency_key=IdempotencyKey.for_submit(member_id, opportunity_id),
            charges=[BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY)],
            autonomy=AutonomyAction.SUBMIT,
            reason="pre-check before tailoring",
        )

    # ------------------------------------------------------------------ prepare

    async def _prepare(
        self,
        runner: StepRunner,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        config: SnoozeHireConfig,
        metered: MeteredDriver,
    ) -> Provenance:
        inputs = _Inputs.model_validate(
            await run_guarded(runner, "load_inputs", lambda: self._load_inputs(member_id))
        )
        opp = await self._load(member_id, opportunity_id)
        jd = JdExtraction.model_validate(
            await run_guarded(runner, "jd_extract", lambda: self._extract(member_id, opp, metered))
        )
        loop = AtsLoop(self._s.ats, config.ats_loop)
        request = AtsLoopInput(
            member_id=member_id,
            opportunity_id=opportunity_id,
            fact_bank=inputs.fact_bank,
            jd=jd,
            jd_text=opp.posting.description,
            contact=inputs.contact,
            out_dir=self._s.data_root / member_id / "resumes" / opportunity_id,
        )
        result = await loop.run(request, metered, steps=runner)
        data = await run_guarded(
            runner,
            "mark_prepared",
            lambda: self._mark_prepared(
                member_id, opportunity_id, result.provenance, opp.posting.description
            ),
        )
        return Provenance.model_validate(data)

    async def _load_inputs(self, member_id: MemberId) -> JsonDict:
        fact_bank = await self._s.fact_banks.latest(member_id)
        if fact_bank is None:
            raise Parked(
                ParkReason.OTHER, "no fact bank yet", action="import your resume", step="prepare"
            )
        profile = await self._s.profiles.latest(member_id)
        if profile is None:
            raise Parked(
                ParkReason.OTHER, "no profile yet", action="finish the setup wizard", step="prepare"
            )
        return _dump(_Inputs(fact_bank=fact_bank, contact=profile.contact))

    async def _extract(
        self, member_id: MemberId, opp: Opportunity, metered: MeteredDriver
    ) -> JsonDict:
        try:
            jd = await self._s.jd_extractor.extract(member_id, opp.posting, metered)
        except (KillSwitchEngaged, ModulePaused):
            raise
        except SnoozeHireError as exc:
            raise self._driver_failure(metered, exc, step="prepare") from exc
        return _dump(jd)

    def _driver_failure(
        self, metered: MeteredDriver, exc: SnoozeHireError, *, step: str
    ) -> SnoozeHireError:
        if metered.exhausted:
            return Parked(ParkReason.BUDGET_EXCEEDED, "the model budget ran out (T7)", step=step)
        last = metered.steps[-1] if metered.steps else None
        if last is not None and (last.error or "").startswith(TOKEN_INVALID):
            return Parked(
                ParkReason.TOKEN_INVALID,
                "the Claude token was rejected",
                action="paste a new token",
                step=step,
            )
        return RetryLater(f"model step failed: {exc.message}")

    async def _mark_prepared(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        provenance: Provenance,
        jd_text: str,
    ) -> JsonDict:
        stored = await self._s.provenance.save(provenance, jd_text)
        chosen = next(
            (it for it in stored.iterations if it.iteration == stored.chosen_iteration), None
        )
        if chosen is not None:
            # C10: link the chosen resume to the opportunity; the browser's ATS gate
            # compares it with the file about to be uploaded (ADR-0005).
            await self._s.store.record_preparation(
                member_id,
                opportunity_id,
                ats_score=chosen.combined_score,
                resume_sha256=stored.artifact.sha256,
                fact_bank_version=stored.fact_bank_version,
            )
        await self._ensure_state(
            member_id, opportunity_id, LifecycleState.PREPARED, "tailored resume ready (C10)"
        )
        return _dump(stored)

    # ------------------------------------------------------------------ apply

    async def _apply(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        config: SnoozeHireConfig,
        metered: MeteredDriver,
        plan: _Plan,
    ) -> JsonDict:
        await self._ensure_running(member_id)
        opp = await self._load(member_id, opportunity_id)
        # Steps are at-least-once: never apply again over a recorded submit (R1, BF2).
        if opp.state in POST_SUBMIT_STATES:
            msg = f"already {opp.state.value} (R1)"
            raise SkipJob(msg)
        if opp.state is LifecycleState.UNKNOWN:
            raise Parked(
                ParkReason.UNCONFIRMED_SUBMIT,
                "a submit was not confirmed; check the portal before any retry (BF2)",
                step="apply",
            )
        if opp.parked is not None:
            msg = "parked meanwhile; waiting for the member"
            raise SkipJob(msg)
        if not await metered.sync():  # T7: a refused budget means park the job
            raise Parked(
                ParkReason.BUDGET_EXCEEDED,
                "the application's model budget is used up (T7)",
                action="raise the budget or apply by hand",
                step="apply",
            )
        provenance = await self._s.provenance.get(member_id, opportunity_id)
        if provenance is None:
            raise RetryLater("no prepared resume for this job yet")
        route = opp.posting.apply_route
        apply_url = route.url or ""
        hosts = allowed_hosts(apply_url, route.portal)
        if not hosts:
            raise Parked(
                ParkReason.OTHER,
                "the apply link has no host",
                action="check the link",
                step="apply",
            )
        country = next((loc.country for loc in opp.posting.locations if loc.country), None)
        job = ApplyJob(
            member_id=member_id,
            opportunity_id=opportunity_id,
            posting=opp.posting,
            apply_url=apply_url,
            portal=route.portal,
            allowed_hosts=hosts,
            idempotency_key=IdempotencyKey.for_submit(member_id, opportunity_id),
            resume=provenance.artifact,
            country=country,
            dry_run=plan.dry_run or plan.hold_for_approval,
        )
        outcome = await self._s.apply.apply(job, driver=metered)
        return _dump(outcome)

    # ------------------------------------------------------------------ record

    async def _record(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        outcome: ApplyOutcome,
        plan: _Plan,
        provenance: Provenance | None,
    ) -> JsonDict:
        if provenance is None:
            provenance = await self._s.provenance.get(member_id, opportunity_id)
        chosen = (
            next(
                (it for it in provenance.iterations if it.iteration == provenance.chosen_iteration),
                None,
            )
            if provenance
            else None
        )
        extra: dict[str, object] = {
            "ats_score": chosen.combined_score if chosen else None,
            "iterations": len(provenance.iterations) if provenance else 0,
            "stop_reason": provenance.stop_reason if provenance else None,
        }
        status = outcome.status
        state_for = {
            ApplyStatus.SUBMITTED: LifecycleState.SUBMITTED,
            ApplyStatus.SUBMITTED_UNPLANNED: LifecycleState.SUBMITTED_UNPLANNED,
            ApplyStatus.UNKNOWN: LifecycleState.UNKNOWN,
            ApplyStatus.CLOSED: LifecycleState.SCREENED_CLOSED,
        }
        if status is ApplyStatus.FAILED and outcome.failure is FailureKind.EXPIRED:
            status = ApplyStatus.CLOSED
        if status in state_for:
            target = state_for[status]
            await self._ensure_state(
                member_id, opportunity_id, target, outcome.reason or status.value
            )
            if status is ApplyStatus.UNKNOWN:
                await self._park_now(
                    member_id,
                    opportunity_id,
                    ParkInfo(
                        reason=ParkReason.UNCONFIRMED_SUBMIT,
                        detail="submit pressed but no confirmation was detected (BF2)",
                        action="check whether the application went through",
                        step="apply",
                    ),
                )
            run_status = {
                ApplyStatus.SUBMITTED: JobRunStatus.SUBMITTED,
                ApplyStatus.SUBMITTED_UNPLANNED: JobRunStatus.SUBMITTED_UNPLANNED,
                ApplyStatus.UNKNOWN: JobRunStatus.UNKNOWN,
                ApplyStatus.CLOSED: JobRunStatus.CLOSED,
            }[status]
            park_reason = ParkReason.UNCONFIRMED_SUBMIT if status is ApplyStatus.UNKNOWN else None
            return self._report_json(
                member_id, opportunity_id, run_status, outcome.reason, target, park_reason, extra
            )
        if status is ApplyStatus.READY:
            if plan.hold_for_approval:
                info = ParkInfo(
                    reason=ParkReason.OTHER,
                    detail="ready to submit; automatic submit is switched off (H6)",
                    action="review and approve the submit",
                    step="apply",
                )
                await self._park_now(member_id, opportunity_id, info)
                return self._report_json(
                    member_id,
                    opportunity_id,
                    JobRunStatus.PARKED,
                    info.detail,
                    None,
                    info.reason,
                    extra,
                )
            return self._report_json(
                member_id,
                opportunity_id,
                JobRunStatus.READY,
                outcome.reason or "dry run (H4)",
                None,
                None,
                extra,
            )
        if status is ApplyStatus.PARKED and outcome.park is not None:
            await self._park_now(member_id, opportunity_id, outcome.park)
            return self._report_json(
                member_id,
                opportunity_id,
                JobRunStatus.PARKED,
                outcome.park.detail,
                None,
                outcome.park.reason,
                extra,
            )
        if status is ApplyStatus.FAILED and outcome.failure is FailureKind.PERMANENT:
            info = ParkInfo(reason=ParkReason.ADAPTER_FAILED, detail=outcome.reason, step="apply")
            await self._park_now(member_id, opportunity_id, info)
            return self._report_json(
                member_id,
                opportunity_id,
                JobRunStatus.PARKED,
                outcome.reason,
                None,
                info.reason,
                extra,
            )
        return self._report_json(
            member_id,
            opportunity_id,
            JobRunStatus.FAILED,
            outcome.reason or "apply failed",
            None,
            None,
            extra,
        )

    async def _ensure_state(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        target: LifecycleState,
        reason: str,
    ) -> None:
        """Move to ``target`` unless already there (idempotent; another writer such as
        the browser's submit handler may have recorded it first)."""
        opp = await self._load(member_id, opportunity_id)
        if opp.state is target:
            return
        if not can_transition(opp.state, target):
            _log.warning(
                "not moving %s from %s to %s", opportunity_id, opp.state.value, target.value
            )
            return
        await self._s.store.transition(
            member_id, opportunity_id, target, reason=reason, actor=_ACTOR
        )

    # ------------------------------------------------------------------ parking, reports

    async def _park_now(
        self, member_id: MemberId, opportunity_id: OpportunityId, info: ParkInfo
    ) -> None:
        await self._s.store.park(member_id, opportunity_id, info)
        if info.reason is ParkReason.TOKEN_INVALID:
            await self._s.policy.pause(member_id, None, PauseReason.TOKEN_INVALID, info.detail)
        notifier = self._s.notifier
        if notifier is not None:
            await notifier.notify(
                Notification(
                    member_id=member_id,
                    kind=NotificationKind.TOKEN_INVALID
                    if info.reason is ParkReason.TOKEN_INVALID
                    else NotificationKind.PARKED,
                    priority=Priority.HIGH
                    if info.reason is ParkReason.TOKEN_INVALID
                    else Priority.NORMAL,
                    title=f"Job parked: {info.reason.value.replace('_', ' ')}",
                    body=info.detail,
                    opportunity_id=opportunity_id,
                    park_reason=info.reason,
                    dedupe_key=f"park:{member_id}:{opportunity_id}:{info.reason.value}",
                )
            )

    async def _park(
        self, runner: StepRunner, member_id: MemberId, opportunity_id: OpportunityId, info: ParkInfo
    ) -> JobRunReport:
        async def park() -> JsonDict:
            opp = await self._load(member_id, opportunity_id)
            await self._park_now(member_id, opportunity_id, info)
            return self._report_json(
                member_id,
                opportunity_id,
                JobRunStatus.PARKED,
                info.detail,
                opp.state,
                info.reason,
                {},
            )

        try:
            return JobRunReport.model_validate(await run_guarded(runner, "park", park))
        except SkipJob as exc:
            return self._report(member_id, opportunity_id, JobRunStatus.SKIPPED, exc.message)

    def _report_json(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        status: JobRunStatus,
        detail: str,
        state: LifecycleState | None,
        park_reason: ParkReason | None,
        extra: dict[str, object],
    ) -> JsonDict:
        report = JobRunReport.model_validate(
            {
                "member_id": member_id,
                "opportunity_id": opportunity_id,
                "status": status,
                "detail": detail,
                "state": state,
                "park_reason": park_reason,
                **extra,
            }
        )
        return _dump(report)

    def _report(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        status: JobRunStatus,
        detail: str,
        metered: MeteredDriver | None = None,
    ) -> JobRunReport:
        return JobRunReport(
            member_id=member_id,
            opportunity_id=opportunity_id,
            status=status,
            detail=detail,
            usage=metered.used if metered else Usage(),
        )
