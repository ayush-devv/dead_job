"""The long-running engine: tool server, durable spine and schedules (ADR-0001, ADR-0003,
H1, H3, H7, H10, PV3, TM7).

:class:`EngineRuntime` starts, in order:

1. the engine's MCP tool server (tier-2 runs connect to it with per-job tokens);
2. the DBOS spine (:class:`DbosSpine`) on the engine's database, sharing the engine's
   job-token service so :meth:`halt` revokes the tokens of running jobs;
3. every member's module schedules in their own time zone (H1);
4. the maintenance timer (:class:`~snoozehire.app.maintenance.RuntimeMaintenance`):
   keep-awake while a run window is open (H10, laptop mode) and the daily retention
   prune of third-party personal data (PV3).

``snoozehire console serve`` runs it for the lifetime of the console process (laptop
and team server, ADR-0011). The apply tick is built into the spine; other modules plug
in as :class:`ModuleRunner` objects: the engine's outreach ticks by default
(:meth:`~snoozehire.app.outreach.EngineOutreach.runners`), plus any ``runners`` given.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.server.keepawake import KeepAwakeController
from snoozehire.spine.dbos_runtime import DbosSpine
from snoozehire.spine.lanes import QueueLimits
from snoozehire.spine.runtime import JobTicket, ModuleRunner, ScheduledModule
from snoozehire.store.db import sync_url

from .engine import Engine
from .maintenance import MemberLister, RuntimeMaintenance

__all__ = ["EngineRuntime", "MemberLister"]

_log = logging.getLogger(__name__)


class EngineRuntime:
    """Starts and stops the tool server, the DBOS spine, the schedules and the
    maintenance timer.

    ``keep_awake`` is the H10 hold the maintenance timer manages; pass one in laptop
    mode (``build_console_deps`` does), leave it None on a server or in tests.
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
    ) -> None:
        self.engine = engine
        self._members = members
        self.spine = DbosSpine(
            engine.services,
            database_url=dbos_database_url or sync_url(engine.db.url),
            limits=limits,
            # Outreach plugs in by default: first emails and follow-ups on the
            # ``follow_ups`` schedule, replies on ``mail_monitor`` (O1-O7, BF23).
            runners={**engine.outreach.runners(), **(runners or {})},
            tokens=engine.tokens,
            polling_interval_s=polling_interval_s,
            extra_config=dict(extra_config or {}),
        )
        self.maintenance = RuntimeMaintenance.for_engine(engine, members, keep_awake=keep_awake)
        self._maintenance_interval = max(maintenance_interval_s, 0.01)
        self._maintenance_task: asyncio.Task[None] | None = None
        self.running = False

    async def start(self) -> None:
        """Start the tool server, launch DBOS (recovering unfinished jobs, H3), apply
        every active member's schedules (H1) and start the maintenance timer."""
        await self.engine.start()
        await self.spine.start()
        self.running = True
        configs = [self.engine.configs.get(member) for member in await self._members()]
        await self.spine.apply_schedules(configs)
        self.start_maintenance()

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

    async def submit(self, member_id: MemberId, opportunity_id: OpportunityId) -> JobTicket:
        """Queue one job durably (at most one active workflow per opportunity)."""
        return await self.spine.submit_job(member_id, opportunity_id)

    async def halt(self, member_id: MemberId | None, reason: str) -> int:
        """Kill switch (H7): engage it, revoke job tokens and cancel queued jobs."""
        await self.engine.policy.kill_switch.engage(
            member_id=member_id, reason=reason, actor="engine"
        )
        return await self.spine.halt(member_id, reason)

    async def stop(self) -> None:
        """Stop the maintenance timer, DBOS (unfinished jobs resume at the next start)
        and the engine."""
        try:
            await self.stop_maintenance()
            if self.running:
                await self.spine.stop()
        finally:
            self.running = False
            await self.engine.close()
