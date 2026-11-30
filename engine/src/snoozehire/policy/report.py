"""One member's policy status: the kill switch, pauses and today's budgets (H7, S1, T4).

``snoozehire policy status``, ``snoozehire doctor`` (ON7) and the conductor's read-only
``status`` MCP tool all read it through :func:`policy_status`, so they always agree.
Nothing here writes: reading the status never pauses, resets or migrates anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import JsonValue

from snoozehire.contracts.policy import PauseReason

from .service import BudgetStatus, SqlPolicyService

__all__ = ["PolicyStatusReport", "policy_status"]


@dataclass(frozen=True, slots=True)
class PolicyStatusReport:
    """What the policy layer currently allows for one member."""

    member_id: str
    kill_switch_engaged: bool
    pauses: dict[str, PauseReason] = field(default_factory=dict[str, PauseReason])
    """Active pauses: ``{module or "*": reason}``."""
    budgets: list[BudgetStatus] = field(default_factory=list[BudgetStatus])

    def exhausted(self) -> list[BudgetStatus]:
        """Budgets used up for today (their side effects are refused until they reset)."""
        return [b for b in self.budgets if b.limit is not None and b.used >= b.limit]

    def lines(self) -> list[str]:
        """The human-readable report ``snoozehire policy status`` prints."""
        lines = [f"kill switch: {'ENGAGED' if self.kill_switch_engaged else 'off'}"]
        if self.pauses:
            lines.extend(f"paused: {m} ({r.value})" for m, r in sorted(self.pauses.items()))
        else:
            lines.append("paused: nothing")
        for item in self.budgets:
            limit = "unlimited" if item.limit is None else f"{item.limit:g}"
            subject = f" [{item.subject}]" if item.subject else ""
            lines.append(f"{item.kind.value}{subject}: {item.used:g} / {limit}")
        return lines

    def to_json(self) -> dict[str, JsonValue]:
        """The report as JSON (no secrets: counters, reasons and module names only)."""
        return {
            "member_id": self.member_id,
            "kill_switch_engaged": self.kill_switch_engaged,
            "pauses": {module: reason.value for module, reason in sorted(self.pauses.items())},
            "budgets": [
                {
                    "kind": b.kind.value,
                    "subject": b.subject,
                    "period": b.period,
                    "used": b.used,
                    "limit": b.limit,
                }
                for b in self.budgets
            ],
        }


async def policy_status(policy: SqlPolicyService, member_id: str) -> PolicyStatusReport:
    """Read ``member_id``'s kill switch, active pauses and budget counters."""
    return PolicyStatusReport(
        member_id=member_id,
        kill_switch_engaged=await policy.kill_switch.is_engaged(member_id),
        pauses=await policy.pauses(member_id),
        budgets=await policy.budget_status(member_id),
    )
