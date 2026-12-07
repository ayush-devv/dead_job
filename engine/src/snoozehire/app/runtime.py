"""The long-running engine: tool server, durable spine and schedules (ADR-0001, ADR-0003,
H1, H3, H7, H10, PV3, TM7).

:class:`EngineRuntime` starts, in order:

1. the engine's MCP tool server (tier-2 runs connect to it with per-job tokens);
2. the DBOS spine (:class:`DbosSpine`) on the engine's database, sharing the engine's
   job-token service so a halt revokes the tokens of running jobs; first, the run log
   rows a stopped engine left ``running`` are closed as ``interrupted`` (H5);
3. every member's module schedules in their own time zone (H1);
4. the maintenance timer (:class:`~snoozehire.app.maintenance.RuntimeMaintenance`):
   keep-awake while a run window is open (H10, laptop mode) and the daily retention
   prune of third-party personal data (PV3);
5. the kill switch (H7): engaging it anywhere stops in-flight work, not only new work.
   An engage in this process (console, WhatsApp, :meth:`EngineRuntime.halt`) reaches a
   listener at once; an engage from another process (``snoozehire policy kill``) is
   found by a short-interval watcher. Either way the engine revokes the member's job
   tokens and kills their running model processes, and the spine cancels their
   unfinished job workflows. Every MCP tool call also re-reads the switch.

``snoozehire console serve`` runs it for the lifetime of the console process (laptop
and team server, ADR-0011). The apply tick is built into the spine; every other
schedule runs the engine's own :class:`ModuleRunner` by default
(:meth:`~snoozehire.app.modules.EngineModules.runners`: discovery, collector, mail
monitor, LinkedIn inbox, follow-ups); ``runners`` replaces any of them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from datetime import datetime

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.policy import KillSwitchState
from snoozehire.server.keepawake import KeepAwakeController
from snoozehire.spine.dbos_runtime import DbosSpine
from snoozehire.spine.lanes import QueueLimits
from snoozehire.spine.runtime import JobTicket, ModuleRunner, ScheduledModule
from snoozehire.store.db import sync_url
from snoozehire.store.runlog import SqlRunLog

from .engine import Engine
from .maintenance import MemberLister, RuntimeMaintenance

__all__ = ["EngineRuntime", "MemberLister"]

_log = logging.getLogger(__name__)
_GLOBAL = "*"


class EngineRuntime:
    """Starts and stops the tool server, the DBOS spine, the schedules, the maintenance
    timer and the kill-switch watcher.

    ``keep_awake`` is the H10 hold the maintenance timer manages; pass one in laptop
    mode (``build_console_deps`` does), leave it None on a server or in tests.
    ``kill_switch_poll_s`` is how often the switch is re-read for an engage made by
    another process (H7).
    """

    def __init__(
        self,
        engine: Engine,
        *,
        members: MemberLister,
        runners: Mapping[ScheduledModule, ModuleRunner] | None = None,
        limits: QueueLimits | None = None,
        dbos_database_url: str | None = None,
        polling_interval_s: float = 1.0,
        extra_config: Mapping[str, object] | None = None,
        keep_awake: KeepAwakeController | None = None,
        maintenance_interval_s: float = 60.0,
        kill_switch_poll_s: float = 2.0,
    ) -> None:
        self.engine = engine
        self._members = members
        self.spine = DbosSpine(
            engine.services,
            database_url=dbos_database_url or sync_url(engine.db.url),
            limits=limits,
            # H1: every schedule has its module's runner (discovery, collector, mail
            # monitor, LinkedIn inbox, follow-ups); ``runners`` overrides any of them.
            runners={**engine.modules.runners(), **(runners or {})},
            tokens=engine.tokens,
            polling_interval_s=polling_interval_s,
            extra_config=dict(extra_config or {}),
        )
        self.maintenance = RuntimeMaintenance.for_engine(engine, members, keep_awake=keep_awake)
        self._maintenance_interval = max(maintenance_interval_s, 0.01)
        self._maintenance_task: asyncio.Task[None] | None = None
        self._kill_poll = max(kill_switch_poll_s, 0.01)
        self._kill_task: asyncio.Task[None] | None = None
        self._halted: dict[str, datetime] = {}
        """The engage (``changed_at``) each scope was last halted for."""
        self._last_cancelled = 0
        self.running = False

    async def start(self) -> None:
        """Start the tool server, launch DBOS (recovering unfinished jobs, H3), apply
        every active member's schedules (H1), then the maintenance timer and the
        kill-switch watcher."""
        await self.engine.start()
        await self.close_stale_runs()
        await self.spine.start()
        self.running = True
        configs = [self.engine.configs.get(member) for member in await self._members()]
        await self.spine.apply_schedules(configs)
        self.start_maintenance()
        await self.start_kill_switch_watch()

    async def close_stale_runs(self) -> int:
        """Close the runs a stopped engine left ``running`` as ``interrupted`` (H5),
        before DBOS resumes anything: nothing of this process runs yet. Seen live,
        restarts left apply runs ``running`` for good. A resumed job still reports to
        its run. Never stops the start; returns how many were closed."""
        log = SqlRunLog(self.engine.db)
        closed = 0
        for member in await self._members():
            try:
                closed += await log.interrupt_running(
                    member, "the engine stopped before the run finished"
                )
            except Exception:
                _log.warning("could not close the stale runs of %s", member, exc_info=True)
        return closed

    def start_maintenance(self) -> None:
        """Start the maintenance timer: a tick now, then every interval (H10, PV3)."""
        if self._maintenance_task is None or self._maintenance_task.done():
            self._maintenance_task = asyncio.create_task(self._maintain())

    async def _maintain(self) -> None:
        while True:
            try:
                await self.maintenance.tick()
            except Exception:
                _log.exception("runtime maintenance failed")
            await asyncio.sleep(self._maintenance_interval)

    async def stop_maintenance(self) -> None:
        """Stop the maintenance timer and release the keep-awake hold (H10)."""
        task, self._maintenance_task = self._maintenance_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.maintenance.close()

    # ------------------------------------------------------------------ kill switch (H7)

    async def start_kill_switch_watch(self) -> None:
        """Listen for engages in this process and watch the stored switch for engages
        from other processes. A switch already engaged at start only blocks new work
        (every job, tick and tool call checks it); nothing is running yet to stop."""
        switch = self.engine.policy.kill_switch
        for scope in [None, *await self._members()]:
            state = await switch.state(scope)
            if state.engaged:
                self._halted[scope or _GLOBAL] = state.changed_at
        switch.add_listener(self._on_engage)
        if self._kill_task is None or self._kill_task.done():
            self._kill_task = asyncio.create_task(self._watch_kill_switch())

    async def stop_kill_switch_watch(self) -> None:
        """Stop listening for and watching the kill switch."""
        self.engine.policy.kill_switch.remove_listener(self._on_engage)
        task, self._kill_task = self._kill_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _on_engage(self, state: KillSwitchState) -> None:
        """An engage in this process: the engine's own listener already revoked the
        tokens and killed the model runs; cancel the job workflows too. The watcher may
        have read the stored engage first and halted it already: once is enough."""
        key = state.member_id or _GLOBAL
        if self._halted.get(key) == state.changed_at:
            return
        self._halted[key] = state.changed_at
        self._last_cancelled = await self._cancel_workflows(state)

    async def _cancel_workflows(self, state: KillSwitchState) -> int:
        if not self.running:
            return 0
        return await self.spine.halt(state.member_id, state.reason)

    async def check_kill_switch(self) -> list[KillSwitchState]:
        """Halt every scope whose switch was engaged since it was last halted (an engage
        from another process); returns the states it acted on."""
        switch = self.engine.policy.kill_switch
        acted: list[KillSwitchState] = []
        for scope in [None, *await self._members()]:
            key = scope or _GLOBAL
            state = await switch.state(scope)
            if not state.engaged:
                self._halted.pop(key, None)
                continue
            if self._halted.get(key) == state.changed_at:
                continue
            self._halted[key] = state.changed_at
            await self.engine.halt_runs(scope, state.reason)
            self._last_cancelled = await self._cancel_workflows(state)
            acted.append(state)
        return acted

    async def _watch_kill_switch(self) -> None:
        while True:
            try:
                await self.check_kill_switch()
            except Exception:
                _log.exception("kill switch watch failed")
            await asyncio.sleep(self._kill_poll)

    # ------------------------------------------------------------------ jobs

    async def submit(
        self, member_id: MemberId, opportunity_id: OpportunityId, *, run_id: str | None = None
    ) -> JobTicket:
        """Queue one job durably (at most one active workflow per opportunity);
        ``run_id`` reports it on that run (H5) and charges its run budget (T4)."""
        return await self.spine.submit_job(member_id, opportunity_id, run_id=run_id)

    async def halt(self, member_id: MemberId | None, reason: str) -> int:
        """Kill switch (H7): engage it. Its listeners revoke the job tokens, kill the
        running model processes and cancel unfinished job workflows at once; returns
        how many workflows were cancelled."""
        self._last_cancelled = 0
        await self.engine.policy.kill_switch.engage(
            member_id=member_id, reason=reason, actor="engine"
        )
        return self._last_cancelled

    async def stop(self) -> None:
        """Stop the watchers, DBOS (unfinished jobs resume at the next start) and the
        engine."""
        try:
            await self.stop_kill_switch_watch()
            await self.stop_maintenance()
            if self.running:
                await self.spine.stop()
        finally:
            self.running = False
            await self.engine.close()
