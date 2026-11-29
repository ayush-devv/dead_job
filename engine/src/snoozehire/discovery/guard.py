"""Policy checks every discovery source makes before acting (S1, S7, H7, BUILD_BRIEF rule 3).

* :func:`ensure_running`: the kill switch or a pause stops discovery immediately (H7).
* :func:`charge_linkedin`: every LinkedIn page load is charged to the member's shared
  LinkedIn action budget **before** the page is fetched (S1). A refused charge means no
  fetch.
* :func:`charge_source`: every request to another discovery source (one JobSpy board
  call, one public ATS API request) is charged to that source's own daily budget
  **before** it is made (S1, per source). A refused charge means no request.
* :func:`pause_linkedin`: on a LinkedIn warning, restriction or security check, every
  module that uses the LinkedIn account is paused, and the policy layer notifies the
  member (S7, H7). Nothing tries to get around it.
"""

from __future__ import annotations

from snoozehire.contracts.adapters import SourceContext
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused, SnoozeHireError
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PauseReason,
    PolicyDecision,
    PolicyRefusal,
    PolicyService,
)

__all__ = [
    "LINKEDIN_MODULES",
    "LinkedInBudgetRefused",
    "SourceBudgetRefused",
    "charge_linkedin",
    "charge_source",
    "ensure_running",
    "pause_linkedin",
]

LINKEDIN_MODULES: tuple[ModuleName, ...] = (
    ModuleName.APPLY,
    ModuleName.DISCOVERY,
    ModuleName.COLLECTOR,
    ModuleName.INBOX,
)
"""Modules that act on the member's LinkedIn account (S7: all pause together)."""


class LinkedInBudgetRefused(SnoozeHireError):
    """The policy layer refused a LinkedIn page action (S1); nothing was fetched."""

    code = "linkedin_budget_refused"

    def __init__(self, decision: PolicyDecision) -> None:
        refusal = decision.refusal.value if decision.refusal else "refused"
        super().__init__(f"LinkedIn action refused ({refusal}): {decision.detail}")
        self.decision = decision


class SourceBudgetRefused(SnoozeHireError):
    """The policy layer refused a request to a non-LinkedIn source (S1); nothing was
    requested."""

    code = "source_budget_refused"

    def __init__(self, source: str, decision: PolicyDecision) -> None:
        refusal = decision.refusal.value if decision.refusal else "refused"
        super().__init__(f"{source}: daily request budget refused ({refusal}): {decision.detail}")
        self.source = source
        self.decision = decision


async def ensure_running(
    policy: PolicyService, member_id: str, module: ModuleName = ModuleName.DISCOVERY
) -> None:
    """Raise :class:`KillSwitchEngaged` or :class:`ModulePaused` when discovery must stop."""
    if await policy.kill_switch.is_engaged(member_id):
        raise KillSwitchEngaged("discovery stopped by the kill switch")
    reason = await policy.paused_reason(member_id, module)
    if reason is not None:
        raise ModulePaused(module.value, reason.value)


async def charge_linkedin(ctx: SourceContext, *, actions: int = 1) -> None:
    """Charge ``actions`` LinkedIn page actions before fetching (S1).

    Raises :class:`KillSwitchEngaged` or :class:`ModulePaused` when those refused it, and
    :class:`LinkedInBudgetRefused` when the daily budget is spent.
    """
    decision = await ctx.policy.charge(
        ctx.member_id,
        ModuleName.DISCOVERY,
        [BudgetCharge(kind=BudgetKind.LINKEDIN_ACTIONS_PER_DAY, amount=float(actions))],
    )
    if decision.allowed:
        return
    if decision.refusal is PolicyRefusal.KILL_SWITCH:
        raise KillSwitchEngaged(decision.detail)
    if decision.refusal is PolicyRefusal.PAUSED:
        raise ModulePaused(ModuleName.DISCOVERY.value, decision.detail)
    raise LinkedInBudgetRefused(decision)


async def charge_source(ctx: SourceContext, source: str, *, requests: int = 1) -> None:
    """Charge ``requests`` requests to ``source``'s daily budget before making them (S1).

    Raises :class:`KillSwitchEngaged` or :class:`ModulePaused` when those refused it, and
    :class:`SourceBudgetRefused` when the source's budget for today is spent.
    """
    decision = await ctx.policy.charge(
        ctx.member_id,
        ModuleName.DISCOVERY,
        [
            BudgetCharge(
                kind=BudgetKind.SOURCE_REQUESTS_PER_DAY, amount=float(requests), subject=source
            )
        ],
    )
    if decision.allowed:
        return
    if decision.refusal is PolicyRefusal.KILL_SWITCH:
        raise KillSwitchEngaged(decision.detail)
    if decision.refusal is PolicyRefusal.PAUSED:
        raise ModulePaused(ModuleName.DISCOVERY.value, decision.detail)
    raise SourceBudgetRefused(source, decision)


async def pause_linkedin(policy: PolicyService, member_id: str, detail: str) -> None:
    """Pause every LinkedIn-using module after a warning page (S7, H7)."""
    for module in LINKEDIN_MODULES:
        await policy.pause(member_id, module, PauseReason.LINKEDIN_WARNING, detail)
