"""The Naukri action budget, Apply pacing and warning pause (S1, S7).

Naukri is read and applied to only in the member's own signed-in browser, at low volume.
Every page and action on naukri.com (search and apply alike) is charged to the member's
daily ``naukri_actions_per_day`` and paced with a fixed minimum interval; two Apply
clicks are at least ``naukri_min_seconds_between_applies`` apart. Pacing is plain rate
limiting, never randomised (requirements §5.3).

A CAPTCHA, an "unusual activity" page or a block pauses applying for the member and
raises :class:`~snoozehire.contracts.errors.AccountHealthWarning`; the engine never tries
to get around it (S7).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import ClassVar

from snoozehire.contracts.errors import AccountHealthWarning, BudgetExceeded
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason, PolicyService

from .hosts import host_matches
from .linkedin import LinkedInMeter

__all__ = ["NAUKRI_HOSTS", "NaukriBudgetExhausted", "NaukriMeter", "is_naukri_host"]

NAUKRI_HOSTS = ("naukri.com",)
"""The hosts whose pages are metered as Naukri."""


def is_naukri_host(host: str, hosts: Iterable[str] = NAUKRI_HOSTS) -> bool:
    """True when ``host`` is (a subdomain of) one of ``hosts``."""
    return any(host_matches(host, pin) for pin in hosts)


class NaukriBudgetExhausted(BudgetExceeded):
    """The member's daily Naukri action budget is used up (S1)."""

    code = "naukri_budget_exhausted"

    def __init__(self, detail: str = "") -> None:
        super().__init__(BudgetKind.NAUKRI_ACTIONS_PER_DAY, limit=0.0, used=0.0, detail=detail)
        self.message = f"Naukri daily action budget exhausted{': ' + detail if detail else ''}"
        self.args = (self.message,)


class NaukriMeter(LinkedInMeter):
    """Charges and paces Naukri page actions and Apply clicks for one member (S1)."""

    budget_kind: ClassVar[BudgetKind] = BudgetKind.NAUKRI_ACTIONS_PER_DAY

    def _exhausted(self, detail: str) -> BudgetExceeded:
        return NaukriBudgetExhausted(detail)

    def __init__(
        self,
        policy: PolicyService,
        member_id: str,
        *,
        min_interval_seconds: float = 3.0,
        min_seconds_between_applies: float = 240.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(
            policy, member_id, min_interval_seconds=min_interval_seconds, clock=clock, sleep=sleep
        )
        self._between_applies = min_seconds_between_applies
        self._last_apply: float | None = None
        self._apply_lock = asyncio.Lock()

    async def before_apply(self) -> None:
        """Wait until the last Apply click is ``min_seconds_between_applies`` ago, then
        note this one (a fixed interval, never random)."""
        async with self._apply_lock:
            if self._last_apply is not None:
                wait = self._between_applies - (self._clock() - self._last_apply)
                if wait > 0:
                    await self._sleep(wait)
            self._last_apply = self._clock()

    async def report_warning(self, detail: str) -> None:
        """Pause applying for the member (S7) and raise AccountHealthWarning."""
        await self._policy.pause(
            self._member_id, ModuleName.APPLY, PauseReason.NAUKRI_WARNING, detail
        )
        raise AccountHealthWarning("naukri", detail)
