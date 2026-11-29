"""Policy service: caps, budgets, idempotency keys, kill switch, auto-pause, autonomy (S1, S6, S7, T7, H6, H7, R1).

* :class:`SqlPolicyService`: the :class:`~snoozehire.contracts.policy.PolicyService`;
  every side effect goes through :meth:`~SqlPolicyService.authorize`.
* :class:`SqlKillSwitch`: one command stops every module (H7).
* :class:`AutoPause`: the H7 auto-pause triggers (S6, S7, R4, T4, TM3).
* :class:`LinkedInBudget`: the shared LinkedIn action counter (S1).

Owned by the core module (docs/build/BUILD_BRIEF.md section 4).
"""

from .budgets import AUTONOMY_FOR, MANDATORY_CHARGES, ResolvedCharge, limit_for, local_day
from .killswitch import SqlKillSwitch
from .linkedin import LinkedInBudget, raise_for
from .service import BudgetStatus, SqlPolicyService, refusal_for
from .triggers import SOURCE_MODULES, AutoPause

__all__ = [
    "AUTONOMY_FOR",
    "MANDATORY_CHARGES",
    "SOURCE_MODULES",
    "AutoPause",
    "BudgetStatus",
    "LinkedInBudget",
    "ResolvedCharge",
    "SqlKillSwitch",
    "SqlPolicyService",
    "limit_for",
    "local_day",
    "raise_for",
    "refusal_for",
]
