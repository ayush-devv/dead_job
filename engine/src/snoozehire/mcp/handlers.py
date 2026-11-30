"""Tool handlers the spine owns: ``get_job`` and ``park_job`` (ADR-0007, E2, BF11).

Browser, mail, outreach and resume handlers are registered by their modules. These two
only touch the caller's :class:`~snoozehire.mcp.runs.ActiveRun`, found from the verified
token, so a run can describe and park only its own job (TM9).
"""

from __future__ import annotations

import logging

from snoozehire.contracts.errors import NotFound
from snoozehire.contracts.tools import (
    EmptyInput,
    GetJobOutput,
    ParkJobInput,
    ToolContext,
    ToolName,
    ToolOk,
    ToolRegistry,
    model_park_reason,
)

from .runs import ActiveRuns

__all__ = ["GetJobHandler", "ParkJobHandler", "register_spine_tools"]

_log = logging.getLogger(__name__)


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

    The model's reason is untrusted (S3): page text may ask it for a reason with engine
    side effects, e.g. ``token_invalid``, which pauses every module and sends a
    high-priority alert (H7). Only :data:`MODEL_PARK_REASONS` are kept; anything else
    becomes ``low_confidence``.
    """

    def __init__(self, runs: ActiveRuns) -> None:
        self._runs = runs

    async def __call__(self, ctx: ToolContext, args: ParkJobInput, /) -> ToolOk:
        """Record the park request and tell the run to stop."""
        run = self._runs.get(ctx)
        reason = model_park_reason(args.reason)
        if reason is not args.reason:
            _log.warning(
                "park_job asked for the engine-only reason %s; recorded as %s",
                args.reason.value,
                reason.value,
            )
            args = args.model_copy(update={"reason": reason})
        run.record.parks.append(args)
        return ToolOk(ok=True, detail="job parked for the member; stop working on it now")


def register_spine_tools(registry: ToolRegistry, runs: ActiveRuns) -> None:
    """Register ``get_job`` and ``park_job`` backed by ``runs``."""
    registry.register(ToolName.GET_JOB, GetJobHandler(runs))
    registry.register(ToolName.PARK_JOB, ParkJobHandler(runs))
