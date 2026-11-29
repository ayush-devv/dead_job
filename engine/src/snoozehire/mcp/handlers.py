"""Tool handlers the spine owns: ``get_job`` and ``park_job`` (ADR-0007, E2, BF11).

Browser, mail, outreach and resume handlers are registered by their modules. These two
only touch the caller's :class:`~snoozehire.mcp.runs.ActiveRun`, found from the verified
token, so a run can describe and park only its own job (TM9).
"""

from __future__ import annotations

from snoozehire.contracts.errors import NotFound
from snoozehire.contracts.tools import (
    EmptyInput,
    GetJobOutput,
    ParkJobInput,
    ToolContext,
    ToolName,
    ToolOk,
    ToolRegistry,
)

from .runs import ActiveRuns

__all__ = ["GetJobHandler", "ParkJobHandler", "register_spine_tools"]


class GetJobHandler:
    """``get_job``: the one job this run works on, and nothing else (ADR-0007)."""

    def __init__(self, runs: ActiveRuns) -> None:
        self._runs = runs

    async def __call__(self, ctx: ToolContext, args: EmptyInput, /) -> GetJobOutput:
        """Return the run's job description."""
        del args
        run = self._runs.get(ctx)
        if run.job is None:
            msg = "this run has no job"
            raise NotFound(msg)
        return run.job


class ParkJobHandler:
    """``park_job``: the run hands the job to the member (E2, BF11, B6).

    The request is recorded on the run; the spine parks the opportunity in the store
    when the run ends, so the engine stays the only writer of state (ADR-0003).
    """

    def __init__(self, runs: ActiveRuns) -> None:
        self._runs = runs

    async def __call__(self, ctx: ToolContext, args: ParkJobInput, /) -> ToolOk:
        """Record the park request and tell the run to stop."""
        run = self._runs.get(ctx)
        run.record.parks.append(args)
        return ToolOk(ok=True, detail="job parked for the member; stop working on it now")


def register_spine_tools(registry: ToolRegistry, runs: ActiveRuns) -> None:
    """Register ``get_job`` and ``park_job`` backed by ``runs``."""
    registry.register(ToolName.GET_JOB, GetJobHandler(runs))
    registry.register(ToolName.PARK_JOB, ParkJobHandler(runs))
