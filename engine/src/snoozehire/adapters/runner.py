"""Run one tier-1 adapter end to end: ``fill -> submit -> verify`` (X2, R2, BF2, BF5, BF9, S7).

Every failure mode maps to a defined :class:`~snoozehire.contracts.adapters.ApplyOutcome`:
walls and unclear questions park, a BF2 backstop hit becomes ``submitted_unplanned``,
budget and kill-switch stops are retriable failures, and adapter errors keep their
failure kind. Nothing is retried here: the spine decides (BF9).
"""

from __future__ import annotations

import logging

from snoozehire.contracts.adapters import ApplyAdapter, ApplyContext, ApplyOutcome, ApplyStatus
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    AdapterError,
    BudgetExceeded,
    DomainNotAllowed,
    FailureKind,
    KillSwitchEngaged,
    ModulePaused,
    Parked,
)
from snoozehire.contracts.jobs import ParkInfo, ParkReason

from .base import SubmittedDuringFill

__all__ = ["run_apply"]

_log = logging.getLogger(__name__)


def _parked(info: ParkInfo, reason: str = "") -> ApplyOutcome:
    return ApplyOutcome(status=ApplyStatus.PARKED, reason=reason or info.reason.value, park=info)


async def run_apply(adapter: ApplyAdapter, ctx: ApplyContext) -> ApplyOutcome:
    """Apply with ``adapter`` and return the outcome; never raises for expected stops."""
    try:
        report = await adapter.fill(ctx)
        if report.park is not None:
            return _parked(report.park)
        if not report.ready_to_submit:
            return _parked(
                ParkInfo(reason=ParkReason.NEEDS_ANSWER, detail="form not ready", step="fill")
            )
        if ctx.job.dry_run:
            # H4: filled as far as a dry run goes (it never sends a step); no Submit.
            return ApplyOutcome(
                status=ApplyStatus.READY, reason="dry run (H4)", evidence=list(report.evidence)
            )
        outcome = await adapter.submit(ctx)
        if outcome.status is ApplyStatus.SUBMITTED:
            verified = await adapter.verify(ctx)
            if verified.status is ApplyStatus.SUBMITTED:
                outcome.evidence = [*outcome.evidence, *verified.evidence]
        return outcome
    except SubmittedDuringFill as exc:
        out = exc.output
        return ApplyOutcome(
            status=ApplyStatus.SUBMITTED_UNPLANNED,
            reason="BF2 backstop: a non-Submit control submitted the form",
            confirmation_url=out.url or None,
            confirmation_text=out.detail or "confirmation detected after an action",
        )
    except Parked as exc:
        return _parked(exc.info, exc.message)
    except AccountHealthWarning as exc:
        info = ParkInfo(
            reason=ParkReason.ACCOUNT_WARNING, detail=exc.detail[:500], action="check the account"
        )
        return _parked(info, exc.message)
    except BudgetExceeded as exc:
        info = ParkInfo(reason=ParkReason.BUDGET_EXCEEDED, detail=exc.message[:500], step="fill")
        return _parked(info, exc.message)
    except (KillSwitchEngaged, ModulePaused) as exc:
        return ApplyOutcome(
            status=ApplyStatus.FAILED, failure=FailureKind.RETRIABLE, reason=exc.message
        )
    except DomainNotAllowed as exc:
        info = ParkInfo(reason=ParkReason.OTHER, detail=exc.message[:500], action="apply by hand")
        return _parked(info, exc.message)
    except AdapterError as exc:
        _log.info("adapter %s failed: %s", adapter.name, exc.kind.value)
        return ApplyOutcome(status=ApplyStatus.FAILED, failure=exc.kind, reason=exc.message)
