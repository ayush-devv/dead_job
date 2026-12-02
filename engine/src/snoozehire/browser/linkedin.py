"""The shared LinkedIn action budget, pacing and warning pause (S1, S7, H7, ADR-0005 decision 5).

Every LinkedIn navigation or page action, from any module (apply, discovery, collector,
inbox), is charged to the member's one daily budget (``linkedin_actions_per_day``)
through the policy layer, then paced with a fixed minimum interval. Pacing is plain
rate limiting, not evasion: there is no randomisation (requirements §5.3).

A warning, restriction or re-verification page pauses **every** module of the member
and raises :class:`~snoozehire.contracts.errors.AccountHealthWarning`; the engine never
tries to get around it (S7).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import ClassVar

from snoozehire.contracts.errors import (
    AccountHealthWarning,
    BudgetExceeded,
    KillSwitchEngaged,
    ModulePaused,
)
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PauseReason,
    PolicyRefusal,
    PolicyService,
)

from .hosts import host_matches

__all__ = ["LinkedInBudgetExhausted", "LinkedInMeter", "is_linkedin_host"]


class LinkedInBudgetExhausted(BudgetExceeded):
    """The member's daily LinkedIn action budget is used up (S1)."""

    code = "linkedin_budget_exhausted"

    def __init__(self, detail: str = "") -> None:
        super().__init__(BudgetKind.LINKEDIN_ACTIONS_PER_DAY, limit=0.0, used=0.0, detail=detail)
        self.message = f"LinkedIn daily action budget exhausted{': ' + detail if detail else ''}"
        self.args = (self.message,)


def is_linkedin_host(host: str, linkedin_hosts: Iterable[str] = ("linkedin.com",)) -> bool:
    """True when ``host`` is (a subdomain of) one of ``linkedin_hosts``."""
    return any(host_matches(host, pin) for pin in linkedin_hosts)


class LinkedInMeter:
    """Charges and paces LinkedIn page actions for one member (S1)."""

    budget_kind: ClassVar[BudgetKind] = BudgetKind.LINKEDIN_ACTIONS_PER_DAY
    """The daily budget every action is charged to (a subclass meters another site)."""

    def _exhausted(self, detail: str) -> BudgetExceeded:
        return LinkedInBudgetExhausted(detail)

    def __init__(
        self,
        policy: PolicyService,
        member_id: str,
        *,
        min_interval_seconds: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._policy = policy
        self._member_id = member_id
        self._min_interval = min_interval_seconds
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None
        self._lock = asyncio.Lock()
        self.actions = 0
        """Actions charged through this meter (for the run report, H5)."""

    @property
    def member_id(self) -> str:
        """The member whose budget this meter charges."""
        return self._member_id

    async def spend(self, module: ModuleName, *, actions: int = 1, what: str = "") -> None:
        """Charge ``actions`` page actions, then wait out the pacing interval.

        Raises :class:`LinkedInBudgetExhausted`, :class:`KillSwitchEngaged` or
        :class:`ModulePaused` (nothing is charged then).
        """
        if actions < 1:
            msg = "actions must be >= 1"
            raise ValueError(msg)
        async with self._lock:
            decision = await self._policy.charge(
                self._member_id,
                module,
                [BudgetCharge(kind=self.budget_kind, amount=float(actions))],
            )
            if not decision.allowed:
                detail = decision.detail or what
                if decision.refusal is PolicyRefusal.KILL_SWITCH:
                    raise KillSwitchEngaged(detail)
                if decision.refusal is PolicyRefusal.PAUSED:
                    raise ModulePaused(module.value, detail)
                raise self._exhausted(detail)
            self.actions += actions
            now = self._clock()
            if self._last is not None:
                wait = self._min_interval - (now - self._last)
                if wait > 0:
                    await self._sleep(wait)
            self._last = self._clock()

    async def report_warning(self, detail: str) -> None:
        """Pause every module of the member (S7, H7) and raise AccountHealthWarning."""
        await self._policy.pause(self._member_id, None, PauseReason.LINKEDIN_WARNING, detail)
        raise AccountHealthWarning("linkedin", detail)
