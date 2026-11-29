"""The long-running engine: tool server, durable spine and schedules (ADR-0001, ADR-0003,
H1, H3, H7, TM7).

:class:`EngineRuntime` starts, in order:

1. the engine's MCP tool server (tier-2 runs connect to it with per-job tokens);
2. the DBOS spine (:class:`DbosSpine`) on the engine's database, sharing the engine's
   job-token service so :meth:`halt` revokes the tokens of running jobs;
3. every member's module schedules in their own time zone (H1).

``snoozehire console serve`` runs it for the lifetime of the console process (laptop
and team server, ADR-0011). The apply tick is built into the spine; other modules plug
in as :class:`ModuleRunner` objects (``runners``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.spine.dbos_runtime import DbosSpine
from snoozehire.spine.lanes import QueueLimits
from snoozehire.spine.runtime import JobTicket, ModuleRunner, ScheduledModule
from snoozehire.store.db import sync_url

from .engine import Engine

__all__ = ["EngineRuntime", "MemberLister"]

type MemberLister = Callable[[], Awaitable[Sequence[MemberId]]]
"""Returns the IDs of every active member (the console's member directory)."""


class EngineRuntime:
    """Starts and stops the tool server, the DBOS spine and the schedules."""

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
    ) -> None:
        self.engine = engine
        self._members = members
        self.spine = DbosSpine(
            engine.services,
            database_url=dbos_database_url or sync_url(engine.db.url),
            limits=limits,
            runners=runners,
            tokens=engine.tokens,
            polling_interval_s=polling_interval_s,
            extra_config=dict(extra_config or {}),
        )
        self.running = False

    async def start(self) -> None:
        """Start the tool server, launch DBOS (recovering unfinished jobs, H3) and apply
        every active member's schedules (H1)."""
        await self.engine.start()
        await self.spine.start()
        self.running = True
        configs = [self.engine.configs.get(member) for member in await self._members()]
        await self.spine.apply_schedules(configs)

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
        """Stop DBOS (unfinished jobs resume at the next start) and the engine."""
        try:
            if self.running:
                await self.spine.stop()
        finally:
            self.running = False
            await self.engine.close()
