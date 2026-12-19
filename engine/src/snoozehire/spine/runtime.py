"""The spine's runtime interface and the scheduled module ticks (ADR-0003, H1, H7, H10,
TM7).

:class:`SpineRuntime` is what the rest of the engine (console "run now", CLI, plugin)
talks to. ``snoozehire.spine.dbos_runtime.DbosSpine`` implements it on DBOS; a custom
fallback (ADR-0003 option A) can implement the same protocol, because the job workflow
itself only depends on :class:`~snoozehire.spine.steps.StepRunner`.

Schedules come from each member's :class:`ScheduleConfig` and fire in that member's
time zone (H1). Every tick first checks the kill switch, the module's pause and the
run window (H7, H10). The ``apply`` tick is the spine's own: it enqueues the member's
eligible and prepared jobs (the queue then enforces the concurrency limits). Other
modules' ticks run the :data:`ModuleRunner` that module registered.

Every tick that runs is reported in the run log (H5, T4; ``JobServices.run_log``): a
module run opens a row and closes it with the counts of the report its runner returns
(:func:`report_summary`); an apply run opens a row with the number of jobs it started,
and each job workflow adds its outcome and model usage to it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, datetime
from enum import Enum, StrEnum
from typing import Literal, Protocol, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import ServiceUnreachable
from snoozehire.contracts.jobs import LifecycleState, Opportunity, can_transition
from snoozehire.contracts.policy import AuditEvent, ModuleName

from .cooldown import paced, revive_cooled, skip_note, to_skip
from .lanes import Lane
from .revive import revive_answerable
from .self_heal import heal_parked
from .services import JobServices
from .windows import window_open
from .workflow import JobRunReport

__all__ = [
    "MODULE_FOR",
    "JobTicket",
    "ModuleRunner",
    "ModuleTickReport",
    "ScheduledModule",
    "SpineRuntime",
    "Ticker",
    "due_opportunities",
    "posted_at",
    "queue_priority",
    "report_summary",
    "run_error",
    "run_id_for",
]

_log = logging.getLogger(__name__)


class ScheduledModule(StrEnum):
    """The modules with a cron schedule (the fields of ``ScheduleConfig``, H1)."""

    APPLY = "apply"
    DISCOVERY = "discovery"
    FRESH_JOBS = "fresh_jobs"
    COLLECTOR = "collector"
    MAIL_MONITOR = "mail_monitor"
    LINKEDIN_INBOX = "linkedin_inbox"
    FOLLOW_UPS = "follow_ups"
    HUMAN_TODO = "human_todo"


MODULE_FOR: dict[ScheduledModule, ModuleName] = {
    ScheduledModule.APPLY: ModuleName.APPLY,
    ScheduledModule.DISCOVERY: ModuleName.DISCOVERY,
    ScheduledModule.FRESH_JOBS: ModuleName.DISCOVERY,
    ScheduledModule.COLLECTOR: ModuleName.COLLECTOR,
    ScheduledModule.MAIL_MONITOR: ModuleName.MONITOR,
    ScheduledModule.LINKEDIN_INBOX: ModuleName.INBOX,
    ScheduledModule.FOLLOW_UPS: ModuleName.OUTREACH,
    ScheduledModule.HUMAN_TODO: ModuleName.MONITOR,
}
"""Which pausable module (H7) each schedule belongs to."""

type ModuleRunner = Callable[[MemberId, datetime], Awaitable[object]]
"""One scheduled run of a module for one member, registered by that module. What it
returns (its report, or None) is summarised into the run log (H5)."""


class JobTicket(BaseModel):
    """A handle on one enqueued job workflow."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str
    member_id: MemberId
    opportunity_id: OpportunityId
    lane: Lane


class ModuleTickReport(BaseModel):
    """What one scheduled tick did (H5)."""

    model_config = ConfigDict(extra="forbid")

    member_id: MemberId
    module: ScheduledModule
    status: Literal["ran", "stopped", "deferred", "skipped"]
    detail: str = ""
    enqueued: list[str] = Field(default_factory=list[str])
    apply_due: list[str] = Field(
        default_factory=list[str],
        description="Jobs a search found and selected for applying right away, for a "
        "runtime that enqueues outside the tick (DBOS forbids enqueueing inside a step).",
    )


@runtime_checkable
class SpineRuntime(Protocol):
    """Starts job workflows and schedules; DBOS or a fallback implements it."""

    async def start(self) -> None:
        """Start the runtime; resumes workflows interrupted by a crash (H3)."""
        ...

    async def stop(self) -> None:
        """Stop the runtime."""
        ...

    async def submit_job(
        self, member_id: MemberId, opportunity_id: OpportunityId, *, run_id: str | None = None
    ) -> JobTicket:
        """Enqueue the job workflow; a second call while one is active returns it.
        ``run_id`` groups jobs of one scheduled run for its token budget (T4)."""
        ...

    async def wait(self, ticket: JobTicket) -> JobRunReport:
        """Wait for a job workflow to finish and return its report."""
        ...

    async def apply_schedules(self, configs: Sequence[SnoozeHireConfig]) -> None:
        """Replace every member's module schedules (H1)."""
        ...

    async def halt(self, member_id: MemberId | None, reason: str) -> int:
        """Kill-switch support: cancel queued and running jobs of one member (or all).
        Returns how many workflows were cancelled (H7)."""
        ...


_DUE_PAGE = 200
"""Rows read per query while looking for due jobs."""

_FINDS_JOBS = frozenset({ScheduledModule.DISCOVERY, ScheduledModule.FRESH_JOBS})
"""Searches after which applying starts at once when they found eligible jobs."""

_ANY_HOUR = frozenset({ScheduledModule.HUMAN_TODO})
"""Ticks that run outside the run window: the morning to-do only notifies the member."""


def _new_eligible(report: object) -> int:
    """How many new jobs a search report found eligible (0 for any other report)."""
    value = getattr(report, "eligible", 0)
    return value if isinstance(value, int) else 0


def posted_at(opp: Opportunity) -> datetime:
    """When the job was posted, or when the engine first saw it if the site did not say."""
    return opp.posting.posted_at or opp.created_at


_MAX_PRIORITY = 2**31 - 1
"""DBOS's largest queue priority (lower runs first)."""


def queue_priority(opp: Opportunity, now: datetime) -> int:
    """The job's place in the queue: minutes since it was posted (at least 1). DBOS takes
    the lowest number first within a lane, so a job found at noon goes ahead of last
    night's backlog instead of waiting behind it."""
    minutes = int((now - posted_at(opp)).total_seconds() // 60)
    return max(1, min(minutes + 1, _MAX_PRIORITY))


async def held_portals(services: JobServices) -> frozenset[str]:
    """Portals whose adapter is degraded (R4): a run sends at most one job to each."""
    health = services.adapter_health
    return await health.degraded_portals() if health is not None else frozenset[str]()


def one_per_held_portal(opps: Sequence[Opportunity], held: frozenset[str]) -> list[Opportunity]:
    """``opps`` in order, keeping only the first job of each held portal: that one
    tests whether the portal works again, the others wait (R4)."""
    tested: set[str] = set()
    kept: list[Opportunity] = []
    for opp in opps:
        portal = opp.posting.apply_route.portal.value
        if portal in held:
            if portal in tested:
                continue
            tested.add(portal)
        kept.append(opp)
    return kept


async def due_opportunities(
    services: JobServices, member_id: MemberId, limit: int
) -> list[Opportunity]:
    """The member's jobs ready for the job workflow, **newest posting first**: eligible
    or prepared, not parked, and not waiting out a BF9 backoff. A portal whose adapter
    is degraded (R4) gets one job, to test whether it works again; the rest wait.

    Early applicants get read first, so with a daily cap the freshest jobs get the
    applications (they used to go oldest first, behind week-old ones). Every candidate
    is read before sorting, so jobs that are backing off never hide the ones behind."""
    if limit <= 0:
        return []
    ledger = services.attempt_ledger()
    now = services.clock()
    candidates: list[Opportunity] = []
    offset = 0
    while True:
        rows = await services.store.list_for_member(
            member_id,
            states=[LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED],
            parked=False,
            limit=_DUE_PAGE,
            offset=offset,
            oldest_first=True,
        )
        candidates.extend(rows)
        if len(rows) < _DUE_PAGE:
            break
        offset += _DUE_PAGE
    candidates.sort(key=posted_at, reverse=True)
    ready = [opp for opp in candidates if (await ledger.get(member_id, opp.id)).due(now)]
    return one_per_held_portal(ready, await held_portals(services))[:limit]


_ERROR_LIMIT = 300


def run_error(exc: BaseException) -> str:
    """A failed run's ``error``: the type and the first line of the message, cut short.
    The type alone ("Error" for every Playwright failure) said nothing; the first line
    leaves out the call logs and page text that follow it (SEC1)."""
    lines = str(exc).strip().splitlines()
    first = lines[0].strip() if lines else ""
    text = f"{type(exc).__name__}: {first}" if first else type(exc).__name__
    return text[:_ERROR_LIMIT]


def run_id_for(member_id: MemberId, module: ScheduledModule, scheduled_at: datetime) -> str:
    """The ID of one scheduled run, shared by every job it starts (T4 run budget)."""
    return f"{member_id}:{module.value}:{scheduled_at:%Y%m%dT%H%M%S}"


_SUMMARY_DEPTH = 2
_TEXT_LIMIT = 120


def _summary_value(value: object, depth: int) -> JsonValue | None:
    """A bounded, count-only view of one report field: numbers and short words stay,
    lists become their length, mappings of counts (``skip_reasons``) stay, nested
    reports are summarised one level down. Free text that could carry page or mail
    content is cut short."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, str):
        return value[:_TEXT_LIMIT]
    if isinstance(value, list | tuple | set | frozenset):
        return len(cast("Sequence[object]", value))
    if isinstance(value, Mapping):
        items = list(cast("Mapping[object, object]", value).items())
        counts: dict[str, JsonValue] = {
            str(k): v for k, v in items if isinstance(v, int) and not isinstance(v, bool)
        }
        return counts if len(counts) == len(items) else len(items)
    if depth >= _SUMMARY_DEPTH:
        return None
    nested = report_summary(value, depth=depth + 1)
    return nested or None


def report_summary(report: object, *, depth: int = 0) -> dict[str, JsonValue]:
    """The run-log summary of a module's report (H5): its counts, never its content."""
    if report is None:
        return {}
    fields: dict[str, object]
    if isinstance(report, BaseModel):
        fields = {name: getattr(report, name) for name in type(report).model_fields}
    elif isinstance(report, Mapping):
        fields = {str(k): v for k, v in cast("Mapping[object, object]", report).items()}
    else:
        slots: object = getattr(type(report), "__slots__", None)
        names = (
            [slots]
            if isinstance(slots, str)
            else list(cast("Sequence[str]", slots or getattr(report, "__dict__", {})))
        )
        fields = {str(n): getattr(report, str(n), None) for n in names}
        if not fields:
            single = _summary_value(report, depth)
            return {"result": single} if single is not None else {}
    out: dict[str, JsonValue] = {}
    for name, value in fields.items():
        if name.startswith("_"):
            continue
        summary = _summary_value(value, depth)
        if summary is not None:
            out[name] = summary
    return out


class _Submit(Protocol):
    def __call__(
        self, member_id: MemberId, opportunity_id: OpportunityId, *, run_id: str | None = None
    ) -> Awaitable[JobTicket]: ...


class Ticker:
    """Runs one scheduled tick of one module for one member."""

    def __init__(
        self,
        services: JobServices,
        submit: _Submit,
        runners: Mapping[ScheduledModule, ModuleRunner] | None = None,
        *,
        defer_submit: bool = False,
    ) -> None:
        self._s = services
        self._submit = submit
        self._runners = dict(runners or {})
        self._defer_submit = defer_submit
        """True when the runtime enqueues jobs itself after the tick (DBOS: a tick runs
        as a step, and enqueueing inside a step is not allowed)."""

    def register(self, module: ScheduledModule, runner: ModuleRunner) -> None:
        """Register another module's scheduled run; twice is an error."""
        if module is ScheduledModule.APPLY:
            msg = "the apply tick belongs to the spine"
            raise ValueError(msg)
        if module in self._runners:
            msg = f"a runner for {module.value} is already registered"
            raise ValueError(msg)
        self._runners[module] = runner

    def modules(self) -> frozenset[ScheduledModule]:
        """Every module a tick can run: ``apply`` (the spine's own) plus each module with
        a registered runner; any other tick is reported as ``skipped``."""
        return frozenset({ScheduledModule.APPLY, *self._runners})

    async def check(self, member_id: MemberId, module: ScheduledModule) -> ModuleTickReport | None:
        """The report of a tick that must not run (kill switch, pause, run window), or
        None when it may run (H7, H10)."""
        policy = self._s.policy
        if await policy.kill_switch.is_engaged(member_id):
            return ModuleTickReport(
                member_id=member_id, module=module, status="stopped", detail="kill switch engaged"
            )
        paused = await policy.paused_reason(member_id, MODULE_FOR[module])
        if paused is not None:
            return ModuleTickReport(
                member_id=member_id,
                module=module,
                status="stopped",
                detail=f"paused: {paused.value}",
            )
        if module not in _ANY_HOUR and not window_open(
            self._s.config.get(member_id), self._s.clock()
        ):
            return ModuleTickReport(
                member_id=member_id,
                module=module,
                status="deferred",
                detail="outside the run window",
            )
        return None

    async def tick(
        self, member_id: MemberId, module: ScheduledModule, scheduled_at: datetime
    ) -> ModuleTickReport:
        """Run one tick if the kill switch, pause and run window allow it, and report it
        in the run log (H5)."""
        blocked = await self.check(member_id, module)
        if blocked is not None:
            return blocked
        run_id = run_id_for(member_id, module, scheduled_at)
        if module is ScheduledModule.APPLY:
            config = self._s.config.get(member_id)
            return await self._apply_tick(member_id, config, run_id)
        runner = self._runners.get(module)
        if runner is None:
            return ModuleTickReport(
                member_id=member_id, module=module, status="skipped", detail="no runner registered"
            )
        await self.log_open(member_id, run_id, module)
        try:
            result = await runner(member_id, scheduled_at)
        except ServiceUnreachable as exc:
            # No network (the laptop asleep or offline): nothing was done; the next
            # scheduled run tries again. Not a failure of the module.
            await self.log_close(member_id, run_id, "skipped", {"reason": "offline"})
            return ModuleTickReport(
                member_id=member_id, module=module, status="skipped", detail=exc.code
            )
        except Exception as exc:
            await self.log_close(member_id, run_id, "failed", {"error": run_error(exc)})
            raise
        if result is None:
            # The module had nothing to do (no saved search of its kind, or the site it
            # reads cannot be reached): say so, never "finished".
            await self.log_close(member_id, run_id, "skipped", {"reason": "nothing to do"})
            return ModuleTickReport(
                member_id=member_id, module=module, status="skipped", detail="nothing to do"
            )
        try:
            summary = report_summary(result)
        except Exception as exc:  # a report shape the summary does not know
            _log.warning("could not summarise the %s report (%s)", module.value, type(exc).__name__)
            summary = {}
        await self.log_close(member_id, run_id, "finished", summary)
        apply_due: list[str] = []
        if module in _FINDS_JOBS and _new_eligible(result) > 0:
            apply_due = await self._apply_after_finding(member_id, scheduled_at)
        return ModuleTickReport(
            member_id=member_id, module=module, status="ran", apply_due=apply_due
        )

    async def _apply_after_finding(self, member_id: MemberId, scheduled_at: datetime) -> list[str]:
        """Start applying as soon as a search found eligible jobs, instead of waiting for
        the apply schedule: early applicants are read first. Exactly the scheduled apply
        run (:meth:`select_due`: newest first, the daily cap, site pacing); skipped when
        applying is stopped, paused or outside the run window. Never fails the search.

        Returns the selected job IDs when this ticker defers submitting (DBOS enqueues
        them outside the tick's step); otherwise submits them and returns nothing."""
        if await self.check(member_id, ScheduledModule.APPLY) is not None:
            return []
        try:
            config = self._s.config.get(member_id)
            run_id = run_id_for(member_id, ScheduledModule.APPLY, scheduled_at)
            if self._defer_submit:
                due = await self.select_due(member_id, config)
                await self.log_open(member_id, run_id, ScheduledModule.APPLY, jobs=len(due))
                return [opp.id for opp in due]
            await self._apply_tick(member_id, config, run_id)
        except Exception as exc:
            _log.warning("could not start applying after the search (%s)", type(exc).__name__)
        return []

    async def select_due(self, member_id: MemberId, config: SnoozeHireConfig) -> list[Opportunity]:
        """The jobs an apply run starts, for every runtime: revive what can run again
        (answered questions, sites rested after a check), then the due jobs newest first
        within the daily cap, held back on sites that showed a check.

        Found live: the DBOS apply run used only :func:`due_opportunities`, so in the
        real engine a site that showed a CAPTCHA was never slowed down and set-aside jobs
        never came back on their own."""
        await revive_answerable(self._s, member_id)  # questions answerable by now
        await heal_parked(self._s, member_id)  # dead postings close; engine faults retry
        await self._revive_cooled(member_id, config)  # sites that rested after a check
        due = await due_opportunities(self._s, member_id, config.caps.applications_per_day)
        cooldowns = self._s.cooldowns
        if cooldowns is not None:
            due = await paced(cooldowns, due, member_id, config.caps, self._s.clock())
        return due

    async def _apply_tick(
        self, member_id: MemberId, config: SnoozeHireConfig, run_id: str
    ) -> ModuleTickReport:
        due = await self.select_due(member_id, config)
        await self.log_open(member_id, run_id, ScheduledModule.APPLY, jobs=len(due))
        enqueued: list[str] = []
        for opp in due:
            ticket = await self._submit(member_id, opp.id, run_id=run_id)
            enqueued.append(ticket.workflow_id)
        return ModuleTickReport(
            member_id=member_id,
            module=ScheduledModule.APPLY,
            status="ran",
            detail=f"{len(enqueued)} job(s) enqueued",
            enqueued=enqueued,
        )

    async def _revive_cooled(self, member_id: MemberId, config: SnoozeHireConfig) -> None:
        """Unpark the CAPTCHA jobs whose site has rested (one per site); never raises:
        a failure leaves them parked for the member."""
        cooldowns = self._s.cooldowns
        if cooldowns is None:
            return
        try:
            parked = await self._s.store.list_for_member(
                member_id,
                states=[LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED],
                parked=True,
                limit=200,
            )
            ready = await revive_cooled(cooldowns, parked, member_id, config.caps, self._s.clock())
        except Exception:
            _log.warning("could not check the sites that showed a check", exc_info=True)
            return
        for opp in ready:
            try:
                await self._s.store.unpark(
                    member_id,
                    opp.id,
                    resolution="the site rested after a check; trying again, more slowly",
                )
            except Exception:
                _log.warning("could not unpark %s after its site rested", opp.id, exc_info=True)
        try:
            skipped = await to_skip(cooldowns, parked, member_id, config.caps, self._s.clock())
        except Exception:
            _log.warning("could not check the CAPTCHA jobs to skip", exc_info=True)
            return
        for opp in skipped:
            await self._skip_captcha_job(member_id, opp)

    async def _skip_captcha_job(self, member_id: MemberId, opp: Opportunity) -> None:
        """Skip a CAPTCHA job the member is not called in for (:func:`to_skip`); never
        raises: a failure leaves it parked."""
        note = skip_note(opp)
        try:
            if not can_transition(opp.state, LifecycleState.SCREENED_SKIPPED):
                return
            await self._s.store.transition(
                member_id, opp.id, LifecycleState.SCREENED_SKIPPED, reason=note, actor="engine"
            )
            await self._s.store.unpark(member_id, opp.id, resolution=note)
        except Exception:
            _log.warning("could not skip the CAPTCHA job %s", opp.id, exc_info=True)
            return
        _log.info("skipped %s: %s", opp.id, note)
        audit = self._s.audit
        if audit is None:
            return
        try:
            await audit.record(
                AuditEvent(
                    member_id=member_id,
                    actor="engine",
                    action="apply.captcha.skipped",
                    target=opp.id,
                    outcome=LifecycleState.SCREENED_SKIPPED.value,
                    reason=note,
                    details={"park_detail": opp.parked.detail[:200] if opp.parked else ""},
                )
            )
        except Exception:
            _log.warning("could not audit the skipped CAPTCHA job %s", opp.id, exc_info=True)

    async def log_open(
        self, member_id: MemberId, run_id: str, module: ScheduledModule, *, jobs: int | None = None
    ) -> None:
        """Open the run's report row (H5); a run-log failure never stops the run."""
        log = self._s.run_log
        if log is None:
            return
        try:
            await log.open_run(member_id, run_id, module.value, jobs=jobs)
        except Exception as exc:
            _log.warning("could not open the run log for %s (%s)", run_id, type(exc).__name__)

    async def log_close(
        self, member_id: MemberId, run_id: str, status: str, summary: dict[str, JsonValue]
    ) -> None:
        """Close the run's report row (H5); a run-log failure never stops the run."""
        log = self._s.run_log
        if log is None:
            return
        try:
            await log.close_run(member_id, run_id, status=status, summary=summary)
        except Exception as exc:
            _log.warning("could not close the run log for %s (%s)", run_id, type(exc).__name__)
