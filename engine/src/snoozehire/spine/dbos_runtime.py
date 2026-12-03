"""The DBOS-backed spine runtime (ADR-0003 option B, H1, H3, S1, TM7).

* **Durable job workflows.** ``snoozehire.job`` runs :class:`JobWorkflow` with a
  :class:`DbosStepRunner`, so every finished step is checkpointed in the system
  database and a crash or reboot resumes the workflow without redoing it (H3). DBOS
  recovers pending workflows when :meth:`DbosSpine.start` launches it.
* **One queue, two limits.** Jobs go on :data:`~snoozehire.spine.lanes.JOB_QUEUE` with
  ``global_concurrency`` = the server limit (default 3) and ``partition_concurrency``
  = 1; LinkedIn jobs share the member's ``<member>:linkedin`` partition, so a member
  runs at most one LinkedIn job at a time (S1, TM7).
* **At most one active workflow per opportunity.** DBOS does not support
  deduplication IDs on partitioned queues, so :meth:`DbosSpine.submit_job` looks for
  an active workflow with the opportunity's ID prefix under a process-wide lock (the
  engine process is the only one that enqueues). Once that workflow finished, a new
  one may start, for example after the member resolved a park (H9).
* **Schedules.** Each member's :class:`ScheduleConfig` crons become DBOS schedules in
  the member's time zone (H1). A tick checks the kill switch, pause and run window,
  then runs the module; the apply tick selects due jobs in a step and enqueues them
  outside the workflow (DBOS does not allow enqueueing inside a step; ticks are
  periodic and enqueueing is idempotent, so a lost tick is caught by the next one).
* **Kill switch.** :meth:`DbosSpine.halt` revokes the member's job tokens, so running
  model runs lose their tools at once, and cancels queued and running job workflows
  (DBOS stops a cancelled workflow at its next step) (H7).

DBOS is a process-wide singleton: one :class:`DbosSpine` per process.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import sqlite3
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast

import tzlocal
from dbos import (
    DBOS,
    DBOSConfig,
    Queue,
    ScheduleInput,
    SetEnqueueOptions,
    SetWorkflowID,
    WorkflowHandleAsync,
)
from pydantic import BaseModel, ConfigDict, JsonValue

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import NotFound
from snoozehire.mcp.tokens import JobTokenService

from .lanes import JOB_QUEUE, QueueLimits, lane_for, partition_key
from .runtime import (
    JobTicket,
    ModuleRunner,
    ModuleTickReport,
    ScheduledModule,
    Ticker,
    queue_priority,
    run_id_for,
)
from .services import JobServices
from .steps import JsonDict, StepFn
from .workflow import JobRunReport, JobWorkflow

__all__ = [
    "ACTIVE_STATUSES",
    "MIN_SQLITE",
    "SPINE_WORKFLOW_VERSION",
    "DbosSpine",
    "DbosStepRunner",
    "check_sqlite",
    "job_workflow",
    "job_workflow_prefix",
    "module_tick_workflow",
]

_log = logging.getLogger(__name__)

ACTIVE_STATUSES = ["ENQUEUED", "PENDING", "DELAYED"]
"""DBOS statuses of a workflow that has not finished."""

SPINE_WORKFLOW_VERSION = "snoozehire-spine-1"
"""The DBOS application version. DBOS only dequeues and recovers workflows of the
current version; by default that is a hash of the workflow sources, so every engine
update would strand unfinished jobs. Pinned instead: bump it only when the sequence of
named steps in :class:`JobWorkflow` changes incompatibly."""

_active: DbosSpine | None = None

MIN_SQLITE = (3, 42, 0)
"""DBOS stamps its rows with ``unixepoch('subsec')`` on Python 3.12+, which SQLite
added in 3.42. Older SQLite returns NULL there and every insert fails (found live:
Debian 12's 3.40.1 made the server's engine crash-loop at start)."""


def check_sqlite(
    database_url: str, version: tuple[int, int, int] = sqlite3.sqlite_version_info
) -> None:
    """Refuse to start the spine on a SQLite too old for DBOS, with a clear message."""
    if not database_url.startswith("sqlite") or sys.version_info < (3, 12):
        return
    if version < MIN_SQLITE:
        found = ".".join(str(part) for part in version)
        msg = (
            f"this Python's SQLite is {found}; SnoozeHire needs 3.42 or newer. Install "
            "SnoozeHire with a newer Python (e.g. `uv tool install` uses its own) or on a "
            "newer OS (Debian 13, Ubuntu 24.04)."
        )
        raise RuntimeError(msg)


def _spine() -> DbosSpine:
    if _active is None:
        msg = "the DBOS spine is not running in this process"
        raise RuntimeError(msg)
    return _active


def job_workflow_prefix(
    member_id: MemberId | None, opportunity_id: OpportunityId | None = None
) -> str:
    """Workflow ID prefix of one opportunity, one member or every job."""
    if member_id is None:
        return "job:"
    if opportunity_id is None:
        return f"job:{member_id}:"
    return f"job:{member_id}:{opportunity_id}:"


class DbosStepRunner:
    """A :class:`~snoozehire.spine.steps.StepRunner` that checkpoints with DBOS."""

    async def run(self, name: str, fn: StepFn) -> JsonDict:
        """Run ``fn`` as a DBOS step (or return its recorded result on recovery)."""
        return await DBOS.run_step_async({"name": name}, fn)


class _TickContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    member_id: MemberId
    module: ScheduledModule


@DBOS.workflow(name="snoozehire.job")
async def job_workflow(member_id: str, opportunity_id: str, run_id: str | None = None) -> JsonDict:
    """One durable run of the job workflow (H3)."""
    spine = _spine()
    report = await JobWorkflow(spine.services).run(
        member_id, opportunity_id, steps=DbosStepRunner(), run_id=run_id
    )
    return cast("JsonDict", report.model_dump(mode="json"))


@DBOS.workflow(name="snoozehire.module_tick")
async def module_tick_workflow(scheduled_at: datetime, context: Any) -> None:
    """One scheduled tick of one module for one member (H1)."""
    spine = _spine()
    tick = _TickContext.model_validate(context)
    data = await DBOS.run_step_async(
        {"name": "tick"}, spine.tick_step, tick.member_id, tick.module, scheduled_at
    )
    due = [str(x) for x in cast("list[JsonValue]", data.get("due", []))]
    report = ModuleTickReport.model_validate({k: v for k, v in data.items() if k != "due"})
    _log.info("tick %s/%s: %s %s", tick.member_id, tick.module.value, report.status, report.detail)
    run_id = run_id_for(tick.member_id, tick.module, scheduled_at)
    if not due and report.apply_due:
        # A search found eligible jobs: apply right away, as its own apply run.
        due = list(report.apply_due)
        run_id = run_id_for(tick.member_id, ScheduledModule.APPLY, scheduled_at)
    if due:
        # Enqueue outside the workflow context: DBOS forbids it inside a step, and the
        # submit is idempotent, so a lost enqueue is picked up by the next tick.
        loop = asyncio.get_running_loop()
        task = loop.create_task(
            spine.submit_many(tick.member_id, due, run_id=run_id), context=contextvars.Context()
        )
        spine.track(task)


class DbosSpine:
    """:class:`~snoozehire.spine.runtime.SpineRuntime` on DBOS (one per process)."""

    def __init__(
        self,
        services: JobServices,
        *,
        database_url: str,
        limits: QueueLimits | None = None,
        runners: Mapping[ScheduledModule, ModuleRunner] | None = None,
        tokens: JobTokenService | None = None,
        app_name: str = "snoozehire",
        app_version: str = SPINE_WORKFLOW_VERSION,
        polling_interval_s: float = 1.0,
        extra_config: Mapping[str, Any] | None = None,
    ) -> None:
        self.services = services
        self.app_version = app_version
        self.limits = limits or QueueLimits()
        self.ticker = Ticker(services, self.submit_job, runners, defer_submit=True)
        self._tokens = tokens
        self._database_url = database_url
        self._app_name = app_name
        self._polling = polling_interval_s
        self._extra = dict(extra_config or {})
        self._queue: Queue | None = None
        self._submit_lock: asyncio.Lock | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Launch DBOS (recovering interrupted workflows, H3) and declare the queue."""
        global _active
        if _active is not None:
            msg = "a DBOS spine is already running in this process"
            raise RuntimeError(msg)
        check_sqlite(self._database_url)
        config = cast(
            "DBOSConfig",
            {
                "name": self._app_name,
                "system_database_url": self._database_url,
                "application_version": self.app_version,
                "log_level": "WARNING",
                **self._extra,
            },
        )
        DBOS(config=config)
        _active = self
        try:
            DBOS.launch()
            self._queue = await DBOS.register_queue_async(
                JOB_QUEUE,
                global_concurrency=self.limits.server_concurrency,
                partition_concurrency=self.limits.per_member_linkedin,
                polling_interval_sec=self._polling,
            )
        except BaseException:
            DBOS.destroy()
            _active = None
            raise
        self._submit_lock = asyncio.Lock()

    async def stop(self) -> None:
        """Shut DBOS down; unfinished workflows resume at the next start (H3)."""
        global _active
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if _active is self:
            DBOS.destroy()
            _active = None
        self._queue = None

    @property
    def tokens(self) -> JobTokenService | None:
        """The job-token service :meth:`halt` revokes from."""
        return self._tokens

    def track(self, task: asyncio.Task[Any]) -> None:
        """Keep a reference to a detached task until it finishes."""
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ jobs

    def _require_queue(self) -> Queue:
        if self._queue is None:
            msg = "the DBOS spine is not started"
            raise RuntimeError(msg)
        return self._queue

    async def _active_workflow(
        self, member_id: MemberId, opportunity_id: OpportunityId
    ) -> str | None:
        # Only this version's workflows can still run; an older version's unfinished
        # workflow would never be dequeued, so it must not block a new run.
        rows = await DBOS.list_workflows_async(
            workflow_id_prefix=job_workflow_prefix(member_id, opportunity_id),
            status=ACTIVE_STATUSES,
            app_version=self.app_version,
            load_input=False,
            load_output=False,
        )
        return rows[0].workflow_id if rows else None

    async def submit_job(
        self, member_id: MemberId, opportunity_id: OpportunityId, *, run_id: str | None = None
    ) -> JobTicket:
        """Enqueue the job workflow, or return the one already active (R1, S1).
        ``run_id`` ties the job to a scheduled run's token budget (T4)."""
        queue = self._require_queue()
        opp = await self.services.store.get(member_id, opportunity_id)
        if opp is None:
            msg = f"no opportunity {opportunity_id} for this member"
            raise NotFound(msg)
        lane = lane_for(opp.posting)
        lock = self._submit_lock or asyncio.Lock()
        async with lock:
            existing = await self._active_workflow(member_id, opportunity_id)
            if existing is not None:
                return JobTicket(
                    workflow_id=existing,
                    member_id=member_id,
                    opportunity_id=opportunity_id,
                    lane=lane,
                )
            workflow_id = f"{job_workflow_prefix(member_id, opportunity_id)}{uuid.uuid4().hex[:12]}"
            with (
                SetWorkflowID(workflow_id),
                SetEnqueueOptions(
                    queue_partition_key=partition_key(member_id, lane, opportunity_id),
                    # Newest posting first within the lane (early applicants are read).
                    priority=queue_priority(opp, self.services.clock()),
                ),
            ):
                handle = await queue.enqueue_async(job_workflow, member_id, opportunity_id, run_id)
        return JobTicket(
            workflow_id=handle.get_workflow_id(),
            member_id=member_id,
            opportunity_id=opportunity_id,
            lane=lane,
        )

    async def submit_many(
        self,
        member_id: MemberId,
        opportunity_ids: Sequence[OpportunityId],
        *,
        run_id: str | None = None,
    ) -> list[JobTicket]:
        """Submit several jobs; one failing submit does not stop the others."""
        tickets: list[JobTicket] = []
        for opportunity_id in opportunity_ids:
            try:
                tickets.append(await self.submit_job(member_id, opportunity_id, run_id=run_id))
            except Exception:
                _log.exception("could not enqueue %s for %s", opportunity_id, member_id)
        return tickets

    async def wait(self, ticket: JobTicket) -> JobRunReport:
        """Wait for the workflow and return its report."""
        handle = cast(
            "WorkflowHandleAsync[JsonDict]", await DBOS.retrieve_workflow_async(ticket.workflow_id)
        )
        result = await handle.get_result()
        return JobRunReport.model_validate(result)

    async def halt(self, member_id: MemberId | None, reason: str) -> int:
        """Revoke job tokens and cancel unfinished job workflows (H7)."""
        if self._tokens is not None:
            if member_id is None:
                self._tokens.revoke_all()
            else:
                self._tokens.revoke_member(member_id)
        rows = await DBOS.list_workflows_async(
            workflow_id_prefix=job_workflow_prefix(member_id),
            status=ACTIVE_STATUSES,
            load_input=False,
            load_output=False,
        )
        ids = [row.workflow_id for row in rows]
        if ids:
            await DBOS.cancel_workflows_async(ids)
        _log.warning(
            "halted %d job workflow(s) for %s: %s", len(ids), member_id or "everyone", reason
        )
        return len(ids)

    # ------------------------------------------------------------------ schedules

    async def tick_step(
        self, member_id: MemberId, module: ScheduledModule, scheduled_at: datetime
    ) -> JsonDict:
        """The body of a scheduled tick, run as one DBOS step. For ``apply`` it only
        selects the due jobs; :func:`module_tick_workflow` enqueues them."""
        if module is ScheduledModule.APPLY:
            report = await self.ticker.check(member_id, module)
            if report is not None:
                return cast("JsonDict", report.model_dump(mode="json"))
            config = self.services.config.get(member_id)
            due = await self.ticker.select_due(member_id, config)
            ids: list[JsonValue] = [opp.id for opp in due]
            # H5/T4: the run's report row; each job workflow adds its outcome to it.
            await self.ticker.log_open(
                member_id, run_id_for(member_id, module, scheduled_at), module, jobs=len(ids)
            )
            report = ModuleTickReport(
                member_id=member_id, module=module, status="ran", detail=f"{len(ids)} job(s) due"
            )
            return {**cast("JsonDict", report.model_dump(mode="json")), "due": ids}
        report = await self.ticker.tick(member_id, module, scheduled_at)
        return cast("JsonDict", report.model_dump(mode="json"))

    async def apply_schedules(self, configs: Sequence[SnoozeHireConfig]) -> None:
        """Create or replace every member's module schedules, in their time zone (H1)."""
        entries: list[ScheduleInput] = []
        for config in configs:
            zone = config.timezone or tzlocal.get_localzone_name()
            for module in ScheduledModule:
                entries.append(
                    {
                        "schedule_name": schedule_name(config.member_id, module),
                        "workflow_fn": module_tick_workflow,
                        "schedule": str(getattr(config.schedules, module.value)),
                        "context": {"member_id": config.member_id, "module": module.value},
                        "cron_timezone": zone,
                    }
                )
        if entries:
            await DBOS.apply_schedules_async(entries)

    async def remove_schedules(self, member_id: MemberId) -> None:
        """Delete one member's schedules (member removal, TM2)."""
        for module in ScheduledModule:
            name = schedule_name(member_id, module)
            if await DBOS.get_schedule_async(name) is not None:
                await DBOS.delete_schedule_async(name)


def schedule_name(member_id: MemberId, module: ScheduledModule) -> str:
    """The DBOS schedule name of one member's module."""
    return f"{member_id}:{module.value}"
