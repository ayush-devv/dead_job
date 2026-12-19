"""The per-opportunity job workflow (E1, E2, R1, R3, H3, H4, H6, H7, H9, H10, BF2, C5-C10,
T7, ADR-0001, ADR-0003).

It is plain async code behind a :class:`~snoozehire.spine.steps.StepRunner`, so the
same logic runs on DBOS (durable) or inline (tests, fallback). Every step re-reads the
stored state first: steps are at-least-once, and the engine's state is the source of
truth (ADR-0001 design rule 1).

``plan``
    Kill switch and pause (H7), run window (H10), opportunity state: skip when
    already submitted (R1) or parked (waits for the member), park an unconfirmed
    submit for a re-check (BF2), reconcile a submit key a crashed run left behind (R1,
    H3), dry-check the submit against the policy layer (daily cap S1, autonomy H6)
    before any model token is spent.
``posting_check``
    BF1: one plain HTTP request to the posting page before any tailoring and before the
    browser. A closed posting moves to ``screened_closed`` (no model token, no browser);
    a bot wall or CAPTCHA parks the job (BF5); anything else goes on.
``load_inputs`` / ``jd_extract`` / ``ats_round_N`` / ``ats_render`` / ``mark_prepared``
    Only when the opportunity is not yet prepared: fact bank and profile, JD
    extraction, the member's best resume track for the JD (ON5, C2), the ATS loop
    (C5-C7) rendering the chosen version as PDF, or DOCX when the member or the portal
    asks for it, with the member's own template when it fits (C11), provenance saved
    (C10), ``-> prepared``.
    A resumed job that is already prepared skips all of this (H9).
``apply``
    Re-checks state and the submit key, then writes the apply marker durably and runs
    the apply executor (tier 1 or tier 2) with the :class:`ApplyJob` (pinned hosts,
    idempotency key, the chosen resume). A marker left by an earlier attempt means that
    attempt was interrupted after the browser opened: the job is parked for a portal
    re-check instead of being filled again (BF2, R1; see :mod:`.attempts`), unless that
    attempt stopped between page actions with no submit key reserved: nothing went out,
    so it is applied again (audited).
``record``
    Moves the lifecycle from the engine-observed outcome: ``submitted``,
    ``submitted_unplanned``, ``unknown`` (+ park for a re-check), parked, closed; then
    clears the marker. A retriable failure backs off and, after a few in a row, parks
    (BF9). The outcome is also counted for the adapter that ran: repeated failures mark
    it degraded and pause apply (R4, H7).

Every model step goes through a :class:`MeteredDriver` (T7) whose guard re-checks the
kill switch and pause before each step. The submit itself is authorised by the policy
layer inside the browser's ``submit_application`` (idempotency key, caps, kill switch).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from enum import StrEnum
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from snoozehire.browser.posting import PostingStatus
from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import ResumeConfig, SnoozeHireConfig, template_format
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
    AuditEvent,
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
    OutputFormat,
    Provenance,
    ResumeArtifact,
    ResumeTrack,
)
from snoozehire.driver.claude_code import TOKEN_INVALID
from snoozehire.driver.metered import MeteredDriver
from snoozehire.engine_version import current_engine_version
from snoozehire.tailoring.tracks import select_track

from .apply import adapter_health, allowed_hosts
from .approvals import approval_site, auto_allowable
from .ats_loop import AtsLoop, AtsLoopFailed, AtsLoopInput
from .attempts import AttemptRecord, RetryPolicy
from .cooldown import COOLED_REASONS, engine_handles
from .dead_posting import CLOSABLE_PARKS, closing_note, dead_posting_phrase
from .self_heal import audit_dead_posting
from .services import JobServices
from .steps import (
    InlineStepRunner,
    JsonDict,
    LiveStepRunner,
    RetryLater,
    SkipJob,
    StepRunner,
    run_guarded,
)
from .windows import window_open

__all__ = ["JobRunReport", "JobRunStatus", "JobWorkflow", "choose_output"]

_log = logging.getLogger(__name__)
_ACTOR = "engine"
_KEY_DONE = "done"
_RECHECK_ACTION = (
    "check the portal or your email: confirm it went out, or tell the engine it did not"
)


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
    track_id: str | None = None
    """The resume track the JD was tailored with (ON5, C2), when the member has tracks."""
    usage: Usage = Field(default_factory=Usage)

    def run_log_entry(self) -> dict[str, JsonValue]:
        """This job's line in its run's report (H5): end status, park reason, a short
        detail and the ATS score. Usage goes alongside it (T4)."""
        return {
            "status": self.status.value,
            "park_reason": self.park_reason.value if self.park_reason else None,
            "state": self.state.value if self.state else None,
            "detail": self.detail[:200],
            "ats_score": self.ats_score,
        }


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
    resume_formats: list[OutputFormat] | None = None
    """What the portal's resume upload takes, per its adapter (C11); None: any."""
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


def choose_output(
    resume: ResumeConfig, accepted: Sequence[OutputFormat] | None = None
) -> tuple[OutputFormat, str | None]:
    """The resume format and the member template to render it with (C11).

    PDF by default, or the member's ``resume.output_format``; when the portal's upload
    takes only other formats (``accepted``, from its adapter), the first of those, so a
    DOCX-only portal gets DOCX. The member's template is used only when it renders that
    format (a ``.tex`` template cannot make DOCX); otherwise the built-in ATS template
    renders it. Returns ``(format, template file name or None for the built-in)``."""
    fmt = resume.output_format
    if accepted and fmt not in accepted:
        fmt = accepted[0]
    fixed = template_format(resume.template)
    template = resume.template if fixed is not None and fixed is fmt else None
    return fmt, template


class JobWorkflow:
    """Runs one opportunity from eligible to submitted (or parked) (E2)."""

    def __init__(self, services: JobServices, *, retry: RetryPolicy | None = None) -> None:
        self._s = services
        self._retry_policy = retry or RetryPolicy()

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
        are also charged to that run's budget (T4), and its outcome and usage are added
        to that run's report in a last step (H5), stopped and parked jobs included."""
        runner: StepRunner = steps or InlineStepRunner()
        live = self._s.live
        if live is not None:
            # The console's live view: same steps, same names (replay is unchanged).
            runner = LiveStepRunner(runner, live, member_id, opportunity_id)
        report = await self._run(member_id, opportunity_id, runner, run_id)
        if run_id is not None and self._s.run_log is not None:
            logged_run = run_id

            async def log_step() -> JsonDict:  # a coroutine function, as DBOS steps need
                return await self._log_job(member_id, logged_run, report)

            await runner.run("run_log", log_step)
        if live is not None:
            live.publish(member_id, opportunity_id, "done", "job", report.status.value)
        return report

    async def _log_job(self, member_id: MemberId, run_id: str, report: JobRunReport) -> JsonDict:
        """Add the job to its run's report; a run-log failure never fails the job."""
        log = self._s.run_log
        if log is None:
            return {}
        try:
            await log.add_job(
                member_id,
                run_id,
                report.opportunity_id,
                report.run_log_entry(),
                cast("dict[str, JsonValue]", report.usage.model_dump(mode="json")),
            )
        except Exception as exc:
            _log.warning("could not report the job to run %s (%s)", run_id, type(exc).__name__)
            return {"logged": False}
        return {"logged": True}

    async def _run(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        runner: StepRunner,
        run_id: str | None,
    ) -> JobRunReport:
        metered: MeteredDriver | None = None
        try:
            plan = _Plan.model_validate(
                await run_guarded(runner, "plan", lambda: self._plan(member_id, opportunity_id))
            )
            if plan.action is _Action.STOP:
                return self._report(member_id, opportunity_id, plan.status, plan.detail)
            if plan.action is _Action.PARK and plan.park is not None:
                return await self._park(runner, member_id, opportunity_id, plan.park)
            stopped = await self._check_posting(runner, member_id, opportunity_id)
            if stopped is not None:
                return stopped
            config = plan.config or self._s.config.get(member_id)
            metered = self._metered(member_id, opportunity_id, config, plan.known_portal, run_id)
            provenance: Provenance | None = None
            if plan.action is _Action.PREPARE:
                provenance = await self._prepare(
                    runner, member_id, opportunity_id, config, metered, plan.resume_formats
                )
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
            report = await self._retry(runner, member_id, opportunity_id, exc.message)
            return report.model_copy(update={"usage": metered.used if metered else Usage()})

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
        verdict = await self._reconcile_key(member_id, opp)
        if verdict is not None:
            return _dump(verdict)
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
                # The key appeared since the reconciliation above (another run's submit).
                verdict = await self._reconcile_key(member_id, opp)
                if verdict is not None:
                    return _dump(verdict)
                return _stop(JobRunStatus.DEFERRED, "the submit key changed meanwhile (R1)")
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
        formats = self._s.apply.resume_formats(opp.posting)
        return _dump(
            _Plan(
                action=_Action.APPLY if prepared else _Action.PREPARE,
                known_portal=known_portal,
                resume_formats=list(formats) if formats else None,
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

    async def _reconcile_key(self, member_id: MemberId, opp: Opportunity) -> _Plan | None:
        """R1, BF2, H3: the submit key is in the ledger but the job is not post-submit.

        ``done`` means the engine saw the confirmation and only the lifecycle move was
        lost (a crash after ``complete()``): record the submit. ``reserved`` (a crash
        between ``authorize()`` and ``complete()``) or ``uncertain`` means nobody knows
        whether the portal got it: move to ``unknown`` and park for a re-check, so the
        member can confirm it or release the key (never retried blindly)."""
        policy = self._s.policy
        key = IdempotencyKey.for_submit(member_id, opp.id)
        status = await policy.key_status(member_id, key)
        if status is None:
            return None
        if status == _KEY_DONE:
            grant = await policy.authorization_for_key(member_id, key)
            unplanned = grant is not None and grant.request.autonomy is None
            target = LifecycleState.SUBMITTED_UNPLANNED if unplanned else LifecycleState.SUBMITTED
            if can_transition(opp.state, target):
                await self._s.store.transition(
                    member_id,
                    opp.id,
                    target,
                    reason="the submit key is used: a confirmed submit was not recorded yet "
                    "(crash recovery, R1)",
                    actor=_ACTOR,
                )
                await self._s.attempt_ledger().save(
                    AttemptRecord(member_id=member_id, opportunity_id=opp.id)
                )
                return _Plan(
                    action=_Action.STOP,
                    status=JobRunStatus.SKIPPED,
                    detail=f"already {target.value}: the idempotency key is used (R1)",
                )
        detail = (
            f"the submit key is {status} but no outcome was recorded (the engine stopped "
            "mid-submit); check the portal before any retry (BF2)"
        )
        return _Plan(action=_Action.PARK, park=await self._unconfirmed(member_id, opp, detail))

    async def _unconfirmed(self, member_id: MemberId, opp: Opportunity, detail: str) -> ParkInfo:
        """Move to ``unknown`` (when the lifecycle allows it) and return the BF2 park."""
        if can_transition(opp.state, LifecycleState.UNKNOWN):
            await self._s.store.transition(
                member_id, opp.id, LifecycleState.UNKNOWN, reason=detail[:500], actor=_ACTOR
            )
        return ParkInfo(
            reason=ParkReason.UNCONFIRMED_SUBMIT,
            detail=detail,
            action=_RECHECK_ACTION,
            step="apply",
        )

    # ------------------------------------------------------------------ BF1

    async def _check_posting(
        self, runner: StepRunner, member_id: MemberId, opportunity_id: OpportunityId
    ) -> JobRunReport | None:
        """BF1 before tailoring and the browser: a closed posting ends the run as
        ``closed``, a wall parks it (BF5); None means go on."""
        if self._s.posting_check is None:
            return None
        data = await run_guarded(
            runner, "posting_check", lambda: self._posting_step(member_id, opportunity_id)
        )
        status = PostingStatus(str(data.get("status", PostingStatus.UNKNOWN.value)))
        detail = str(data.get("detail", ""))
        if status is PostingStatus.CLOSED:
            report = self._report(member_id, opportunity_id, JobRunStatus.CLOSED, detail)
            return report.model_copy(update={"state": LifecycleState.SCREENED_CLOSED})
        if status is PostingStatus.BLOCKED:
            info = ParkInfo(
                reason=ParkReason.BOT_WALL,
                detail=f"the posting page is behind a wall (BF1, BF5): {detail}"[:2000],
                action="open the posting yourself, then resume or apply by hand",
                step="prepare",
            )
            return await self._park(runner, member_id, opportunity_id, info)
        return None

    async def _posting_step(self, member_id: MemberId, opportunity_id: OpportunityId) -> JsonDict:
        checker = self._s.posting_check
        if checker is None:
            return {"status": PostingStatus.UNKNOWN.value, "detail": ""}
        opp = await self._load(member_id, opportunity_id)
        result = await checker.check(opp.posting)
        detail = f"the posting is closed (BF1): {result.reason}"[:500]
        if result.status is PostingStatus.CLOSED:
            await self._ensure_state(
                member_id, opportunity_id, LifecycleState.SCREENED_CLOSED, detail
            )
            return {"status": result.status.value, "detail": detail}
        return {"status": result.status.value, "detail": result.reason[:500]}

    # ------------------------------------------------------------------ prepare

    async def prepare_resume(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        guard: Callable[[], Awaitable[None]],
    ) -> Provenance:
        """The opportunity's tailored, parse-checked resume, without applying (C5-C10).

        For routes this workflow does not apply on, such as an "email me" post whose
        message attaches the tailored resume (O3). The stored provenance when the ATS
        loop already ran for the opportunity; otherwise one loop now, inline, on a
        metered driver (T7 budgets) whose ``guard`` runs before every model step (the
        caller's kill switch and pause check, H7). Marks the opportunity ``prepared``.

        Raises :class:`~snoozehire.contracts.errors.Parked` (``AtsLoopFailed``
        included) when no resume can be made, :class:`~snoozehire.spine.steps.RetryLater`
        on a failed model step, and whatever ``guard`` raises."""
        stored = await self._s.provenance.get(member_id, opportunity_id)
        if stored is not None:
            return stored
        config = self._s.config.get(member_id)
        metered = MeteredDriver(
            self._s.driver,
            self._s.policy,
            member_id=member_id,
            opportunity_id=opportunity_id,
            budgets=config.budgets,
            known_portal=True,
            guard=guard,
        )
        return await self._prepare(InlineStepRunner(), member_id, opportunity_id, config, metered)

    async def _prepare(
        self,
        runner: StepRunner,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        config: SnoozeHireConfig,
        metered: MeteredDriver,
        accepted: Sequence[OutputFormat] | None = None,
    ) -> Provenance:
        inputs = _Inputs.model_validate(
            await run_guarded(runner, "load_inputs", lambda: self._load_inputs(member_id))
        )
        opp = await self._load(member_id, opportunity_id)
        jd = JdExtraction.model_validate(
            await run_guarded(runner, "jd_extract", lambda: self._extract(member_id, opp, metered))
        )
        loop = AtsLoop(self._s.ats, config.ats_loop)
        # ON5/C2: pick the member's best track for this JD. Pure code over checkpointed
        # inputs (the JD step, the plan's config), so a replay picks the same one.
        track = self._pick_track(opportunity_id, config.resume, jd)
        fmt, template = choose_output(config.resume, accepted)
        request = AtsLoopInput(
            member_id=member_id,
            opportunity_id=opportunity_id,
            fact_bank=inputs.fact_bank,
            jd=jd,
            jd_text=opp.posting.description,
            contact=inputs.contact,
            out_dir=self._s.data_root / member_id / "resumes" / opportunity_id,
            track=track,
            output_format=fmt,
            template=self._template_path(member_id, template),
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

    @staticmethod
    def _pick_track(
        opportunity_id: OpportunityId, resume: ResumeConfig, jd: JdExtraction
    ) -> ResumeTrack | None:
        """The member's best track for ``jd`` (C2), or None without eligible tracks. The
        choice is recorded in the provenance (``track_id``, C10) and the run report."""
        if not resume.tracks:
            return None
        choice = select_track(resume.tracks, jd)
        _log.info(
            "opportunity %s: resume track %s (scores %s, excluded %s)",
            opportunity_id,
            choice.track.id if choice.track else None,
            choice.scores,
            list(choice.excluded),
        )
        return choice.track

    def _template_path(self, member_id: MemberId, template: str | None) -> str | None:
        """The member's own template file, which must stay inside their templates folder
        (``<data_root>/<member>/templates``; TM2: never another member's files)."""
        if template is None:
            return None
        folder = (self._s.data_root / member_id / "templates").resolve()
        path = (folder / template).resolve()
        if not path.is_relative_to(folder):
            raise Parked(
                ParkReason.OTHER,
                f"the resume template {template!r} is outside your templates folder",
                action=f"put the template in {folder} or use builtin-ats",
                step="prepare",
            )
        return str(path)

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
        verdict = await self._reconcile_key(member_id, opp)
        if verdict is not None:
            if verdict.park is not None:
                raise Parked(
                    verdict.park.reason,
                    verdict.park.detail,
                    action=verdict.park.action,
                    step=verdict.park.step,
                )
            raise SkipJob(verdict.detail)
        ledger = self._s.attempt_ledger()
        attempt = await ledger.get(member_id, opportunity_id)
        if attempt.apply_started_at is not None and attempt.page_call == "idle":
            # An earlier attempt stopped between page calls and reserved no submit key
            # (checked above): a gated Submit reserves it durably before the press, and
            # any other press was followed by the BF2 backstop. Nothing went out: apply.
            attempt = attempt.model_copy(update={"apply_started_at": None, "page_call": None})
            await ledger.save(attempt)
            await self._audit_interrupted(member_id, opportunity_id)
        elif attempt.apply_started_at is not None:
            # An earlier apply attempt opened the browser and never recorded an outcome
            # (a crash; a durable runner is replaying this step). It may already have
            # pressed a submitting control, so check the portal first (BF2, R1).
            info = await self._unconfirmed(
                member_id,
                opp,
                "an earlier apply attempt was interrupted before its outcome was recorded; "
                "check the portal before any retry (BF2)",
            )
            raise Parked(info.reason, info.detail, action=info.action, step=info.step)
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
        job = await self._apply_job(opp, provenance.artifact, plan)
        # Durable before the browser opens; cleared by the record or park step (R1).
        await ledger.save(
            attempt.model_copy(update={"apply_started_at": self._s.clock(), "page_call": None})
        )
        try:
            outcome = await self._s.apply.apply(job, driver=metered)
            if outcome.moved_to is not None:
                # B1: the job applies on the company's own site; later runs go there.
                await self._s.store.set_apply_route(member_id, opportunity_id, outcome.moved_to)
            allowed = await self._auto_allow(opp, outcome, config)
            if allowed is not None:
                # ADR-0005: the employer's own other domain is now allowed; run once more
                # (the same attempt and budget) with it pinned.
                opp = await self._load(member_id, opportunity_id)
                job = await self._apply_job(opp, provenance.artifact, plan)
                outcome = await self._s.apply.apply(job, driver=metered)
                if outcome.moved_to is not None:
                    await self._s.store.set_apply_route(member_id, opportunity_id, outcome.moved_to)
        except SnoozeHireError:
            # Engine errors surface between whole gated-session actions: the session has
            # already settled its submit key and its BF2 backstop, so there is nothing
            # half-done to re-check. Any other exception is treated like a crash.
            await self._end_apply(member_id, opportunity_id)
            raise
        if outcome.status is ApplyStatus.FAILED:
            # H7: a run the kill switch (or a pause) cut short is stopped, not a failure
            # of the adapter (R4) or of the job (BF9). FAILED means nothing was submitted.
            try:
                await self._ensure_running(member_id)
            except (KillSwitchEngaged, ModulePaused):
                await self._end_apply(member_id, opportunity_id)
                raise
        return _dump(outcome)

    async def _audit_interrupted(self, member_id: MemberId, opportunity_id: OpportunityId) -> None:
        """Record that an interrupted attempt that sent nothing is applied again (R1)."""
        if self._s.audit is None:
            return
        try:
            await self._s.audit.record(
                AuditEvent(
                    member_id=member_id,
                    actor=_ACTOR,
                    action="apply.interrupted.retry",
                    target=opportunity_id,
                    outcome="retry",
                    reason="an earlier apply attempt stopped between page actions with no "
                    "submit key reserved: nothing was sent, so it is applied again (R1, BF2)",
                )
            )
        except Exception:  # the audit never decides the apply
            _log.warning("could not audit the retried attempt of %s", opportunity_id)

    async def _apply_job(self, opp: Opportunity, resume: ResumeArtifact, plan: _Plan) -> ApplyJob:
        """The :class:`ApplyJob` for ``opp``'s current route, pinned to its hosts plus the
        sites the member allowed for this employer (ADR-0005, approve once)."""
        member_id, opportunity_id = opp.member_id, opp.id
        route = opp.posting.apply_route
        apply_url = route.url or ""
        hosts = allowed_hosts(apply_url, route.portal)
        approved = await self._s.site_approvals().for_site(member_id, approval_site(apply_url))
        hosts += [h for h in approved if h not in hosts]
        if not hosts:
            raise Parked(
                ParkReason.OTHER,
                "the apply link has no host",
                action="check the link",
                step="apply",
            )
        country = next((loc.country for loc in opp.posting.locations if loc.country), None)
        return ApplyJob(
            member_id=member_id,
            opportunity_id=opportunity_id,
            posting=opp.posting,
            apply_url=apply_url,
            portal=route.portal,
            allowed_hosts=hosts,
            approved_hosts=approved,
            idempotency_key=IdempotencyKey.for_submit(member_id, opportunity_id),
            resume=resume,
            country=country,
            dry_run=plan.dry_run or plan.hold_for_approval,
        )

    async def _auto_allow(
        self, opp: Opportunity, outcome: ApplyOutcome, config: SnoozeHireConfig
    ) -> str | None:
        """ADR-0005, opt-in ``autonomy.allow_employer_domains``: a run parked because the
        apply flow went to the employer's own other domain (same name, see
        :func:`~.approvals.auto_allowable`) gets it allowed without asking; the member is
        told and can remove it on the settings page. Returns the allowed domain, else
        None (the park stands and the member decides)."""
        park = outcome.park
        if (
            not config.autonomy.allow_employer_domains
            or park is None
            or park.reason is not ParkReason.SITE_NOT_ALLOWED
            or not park.host
        ):
            return None
        current = await self._load(opp.member_id, opp.id)
        apply_url = current.posting.apply_route.url or ""
        domain = auto_allowable(park.host, apply_url, current.posting.company)
        site = approval_site(apply_url)
        if domain is None or site is None:
            return None
        try:
            await self._s.site_approvals().approve(opp.member_id, site, park.host)
        except ValueError as exc:  # e.g. the site's approval cap: the member decides
            _log.info("not auto-allowing %s for %s: %s", domain, site, exc)
            return None
        _log.info("auto-allowed %s for %s (ADR-0005)", domain, site)
        try:
            await self._tell_auto_allowed(opp, park.host, site, domain)
        except Exception:  # the approval stands; a failed alert never ends the apply step
            _log.warning("could not report the auto-allowed %s for %s", domain, site)
        return domain

    async def _tell_auto_allowed(self, opp: Opportunity, host: str, site: str, domain: str) -> None:
        """Audit and notify an automatic approval (ADR-0005)."""
        if self._s.audit is not None:
            await self._s.audit.record(
                AuditEvent(
                    member_id=opp.member_id,
                    actor=_ACTOR,
                    action="apply.site_approval.auto",
                    target=site,
                    details={"site": site, "domain": domain, "opportunity_id": opp.id},
                )
            )
        notifier = self._s.notifier
        if notifier is not None:
            await notifier.notify(
                Notification(
                    member_id=opp.member_id,
                    kind=NotificationKind.OTHER,
                    priority=Priority.NORMAL,
                    title=f"Allowed {domain} for {site}",
                    body=(
                        f"The apply flow of {opp.posting.company} went to {host}, a "
                        f"domain with the same name as {site}, so it is now allowed for "
                        "that employer's jobs. Remove it on the Settings page if it is not "
                        "theirs."
                    ),
                    opportunity_id=opp.id,
                    dedupe_key=f"auto-allow:{opp.member_id}:{site}:{domain}",
                )
            )

    # ------------------------------------------------------------------ record

    async def _record(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        outcome: ApplyOutcome,
        plan: _Plan,
        provenance: Provenance | None,
    ) -> JsonDict:
        """Store the outcome, count it for the adapter that ran (R4, H7), then clear the
        apply marker. A retriable failure counts towards the BF9 backoff; any other
        outcome starts the count again. A park or failure whose detail says the posting
        is gone closes the job instead (:mod:`.dead_posting`), before the adapter count:
        a dead posting says nothing about the adapter."""
        outcome = await self._close_if_dead(member_id, opportunity_id, outcome)
        data = await self._record_outcome(member_id, opportunity_id, outcome, plan, provenance)
        await self._count_adapter_result(member_id, opportunity_id, outcome)
        report = JobRunReport.model_validate(data)
        if report.status is JobRunStatus.FAILED:
            failed = await self._note_failure(
                member_id, opportunity_id, report.detail, ParkReason.ADAPTER_FAILED
            )
            return _dump(report.model_copy(update=failed))
        await self._s.attempt_ledger().save(
            AttemptRecord(member_id=member_id, opportunity_id=opportunity_id)
        )
        return data

    async def _close_if_dead(
        self, member_id: MemberId, opportunity_id: OpportunityId, outcome: ApplyOutcome
    ) -> ApplyOutcome:
        """A parked or failed outcome whose words say the posting is gone (a 404, "this
        job has expired", "position has been filled") becomes ``closed``, so the job
        ends in ``screened_closed`` instead of the member's queue. Left as it is when
        the job cannot move there (the park then stands)."""
        if outcome.status is ApplyStatus.PARKED and outcome.park is not None:
            if outcome.park.reason not in CLOSABLE_PARKS:
                return outcome
            text, page_report = outcome.park.detail, True
        elif outcome.status is ApplyStatus.FAILED and outcome.failure is not FailureKind.EXPIRED:
            text, page_report = outcome.reason, False  # an error message: no 404s
        else:
            return outcome
        phrase = dead_posting_phrase(text, page_report=page_report)
        if phrase is None:
            return outcome
        opp = await self._load(member_id, opportunity_id)
        if not can_transition(opp.state, LifecycleState.SCREENED_CLOSED):
            return outcome
        note = closing_note(text, phrase)
        await audit_dead_posting(self._s, member_id, opportunity_id, phrase, note)
        return ApplyOutcome(
            status=ApplyStatus.CLOSED,
            reason=note,
            evidence=outcome.evidence,
            steps=outcome.steps,
            finished_at=outcome.finished_at,
            adapter=outcome.adapter,
        )

    async def _count_adapter_result(
        self, member_id: MemberId, opportunity_id: OpportunityId, outcome: ApplyOutcome
    ) -> None:
        """R4/H7: count the outcome for the adapter that ran (the executor names it; the
        portal stands in when it did not). ``adapter_failures_before_pause`` failures in
        a row, of any jobs, mark the adapter degraded and pause apply. This runs inside
        the checkpointed ``record`` step, so a replayed workflow never counts twice."""
        health = self._s.adapter_health
        ok = adapter_health(outcome)
        if health is None or ok is None:
            return
        opp = await self._load(member_id, opportunity_id)
        portal = opp.posting.apply_route.portal.value
        name = outcome.adapter or f"portal:{portal}"
        try:
            await health.record_adapter_result(member_id, name, ok=ok, portal=portal)
        except Exception:  # the stored outcome must stand; the next result counts again
            _log.exception("could not record the result of adapter %s", name)

    async def _record_outcome(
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
            "track_id": provenance.track_id if provenance else None,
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
            if status is not ApplyStatus.UNKNOWN:
                await self._unpark_stale(member_id, opportunity_id, status)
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
                # The held run filled the form as a dry run: nothing was sent (H4, H6).
                info = ParkInfo(
                    reason=ParkReason.OTHER,
                    detail=(
                        "ready to submit; automatic submit is switched off (H6)"
                        + (f": {outcome.reason}" if outcome.reason else "")
                    )[:2000],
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
            await self._unpark_stale(member_id, opportunity_id, status)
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

    async def _unpark_stale(
        self, member_id: MemberId, opportunity_id: OpportunityId, status: ApplyStatus
    ) -> None:
        """Clear a park the gated session stored during this apply step (the job was not
        parked when the step began) when the run went on to an outcome that needs no
        member action, e.g. a BF6 escalation that submitted after a stuck loop."""
        opp = await self._load(member_id, opportunity_id)
        if opp.parked is not None:
            await self._s.store.unpark(
                member_id,
                opportunity_id,
                resolution=f"superseded by the apply outcome: {status.value}",
            )

    async def _end_apply(self, member_id: MemberId, opportunity_id: OpportunityId) -> None:
        """Clear the apply marker (the outcome, or the BF2 re-check park, is stored)."""
        ledger = self._s.attempt_ledger()
        attempt = await ledger.get(member_id, opportunity_id)
        if attempt.apply_started_at is not None:
            await ledger.save(attempt.model_copy(update={"apply_started_at": None}))

    async def _note_failure(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        detail: str,
        reason: ParkReason,
    ) -> dict[str, object]:
        """BF9: count one more retriable failure and back off, or park after too many.
        Returns the report fields to change."""
        ledger = self._s.attempt_ledger()
        attempt = await ledger.get(member_id, opportunity_id)
        failures = attempt.failures + 1
        retry = self._retry_policy
        if failures >= retry.max_attempts:
            opp = await self._load(member_id, opportunity_id)
            info = ParkInfo(
                reason=reason,
                detail=f"retried {failures} times; last error: {detail}"[:2000],
                action="check the job and the portal, then resume it or apply by hand",
                step="apply" if opp.state is LifecycleState.PREPARED else "prepare",
            )
            # The member's resume starts a fresh count (the park is the record).
            await ledger.save(AttemptRecord(member_id=member_id, opportunity_id=opportunity_id))
            await self._park_now(member_id, opportunity_id, info)
            return {
                "status": JobRunStatus.PARKED,
                "detail": info.detail,
                "state": opp.state,
                "park_reason": info.reason,
            }
        retry_at = self._s.clock() + retry.delay(failures)
        await ledger.save(
            attempt.model_copy(
                update={
                    "apply_started_at": None,
                    "failures": failures,
                    "next_attempt_at": retry_at,
                    "last_error": detail[:500],
                }
            )
        )
        when = retry_at.isoformat(timespec="minutes")
        note = f"{detail}; attempt {failures} of {retry.max_attempts}, next try after {when} (BF9)"
        return {"status": JobRunStatus.FAILED, "detail": note}

    async def _retry(
        self, runner: StepRunner, member_id: MemberId, opportunity_id: OpportunityId, detail: str
    ) -> JobRunReport:
        """A transient failure outside the record step (BF9), counted in its own step so
        a replay does not count it twice."""

        async def retry() -> JsonDict:
            base = JobRunReport(
                member_id=member_id,
                opportunity_id=opportunity_id,
                status=JobRunStatus.FAILED,
                detail=detail,
            )
            update = await self._note_failure(member_id, opportunity_id, detail, ParkReason.OTHER)
            return _dump(base.model_copy(update=update))

        try:
            return JobRunReport.model_validate(await run_guarded(runner, "retry", retry))
        except SkipJob as exc:
            return self._report(member_id, opportunity_id, JobRunStatus.SKIPPED, exc.message)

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
        if info.engine_version is None:  # the engine it parked under (:mod:`.self_heal`)
            info = info.model_copy(update={"engine_version": current_engine_version()})
        await self._s.store.park(member_id, opportunity_id, info)
        if info.reason is ParkReason.TOKEN_INVALID:
            await self._s.policy.pause(member_id, None, PauseReason.TOKEN_INVALID, info.detail)
        notifier = self._s.notifier
        if notifier is not None and info.reason in COOLED_REASONS:
            # The engine retries or skips a CAPTCHA by itself: no alert for it (§12, 20 Dec)
            opp = await self._s.store.get(member_id, opportunity_id)
            if opp is not None and engine_handles(opp):
                notifier = None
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
            await self._end_apply(member_id, opportunity_id)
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
