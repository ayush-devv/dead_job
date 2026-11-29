"""The shared LinkedIn action budget (S1, ``sizing.md`` section 1).

Every LinkedIn page action of every module (search pages, opening JDs, Easy Apply
steps, post scans, inbox checks) is charged to one daily counter,
``linkedin_actions_per_day``, in the member's time zone. Modules call
:meth:`LinkedInBudget.spend` **before** each action.
"""

from __future__ import annotations

from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused, PolicyRefused
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PolicyDecision,
    PolicyRefusal,
    PolicyService,
)

__all__ = ["LinkedInBudget", "raise_for"]


def raise_for(decision: PolicyDecision, module: ModuleName) -> None:
    """Raise the matching error for a refused :class:`PolicyDecision`; no-op if allowed."""
    if decision.allowed or decision.refusal is None:
        return
    if decision.refusal is PolicyRefusal.KILL_SWITCH:
        raise KillSwitchEngaged(decision.detail)
    if decision.refusal is PolicyRefusal.PAUSED:
        raise ModulePaused(module.value, decision.detail)
    raise PolicyRefused(decision.refusal, decision.detail)


class LinkedInBudget:
    """Charge LinkedIn page actions for one member and module (S1)."""

    def __init__(self, policy: PolicyService, member_id: str, module: ModuleName) -> None:
        self._policy = policy
        self._member_id = member_id
        self._module = module

    async def try_spend(self, actions: int = 1) -> PolicyDecision:
        """Charge ``actions`` page actions; a refused decision charges nothing."""
        if actions < 1:
            msg = "actions must be >= 1"
            raise ValueError(msg)
        charge = BudgetCharge(kind=BudgetKind.LINKEDIN_ACTIONS_PER_DAY, amount=float(actions))
        return await self._policy.charge(self._member_id, self._module, [charge])

    async def spend(self, actions: int = 1) -> float:
        """Charge ``actions`` or raise (kill switch, pause, cap). Returns what is left."""
        decision = await self.try_spend(actions)
        raise_for(decision, self._module)
        return decision.remaining.get(BudgetKind.LINKEDIN_ACTIONS_PER_DAY, 0.0)
