"""``MeteredDriver``: every model step of one application is charged to its T7 budget
through the policy layer (T4, T7, BUILD_BRIEF rule 3).

It wraps any :class:`~snoozehire.contracts.driver.BrainDriver` for one member and one
opportunity:

* each step's ``max_turns`` and token limits are clamped to what is left of the
  application's budget (``ModelBudgetConfig``: 15 turns on a known portal, 40 on an
  unknown one, 3M input and 25k output tokens). What is left comes from the policy
  layer's persisted counters, read before the first step and after every step, so a
  resumed job (H9) or a crash-recovered one (H3) never gets a fresh budget; a step may
  start only while at least one turn is left;
* after each step its usage goes to :meth:`PolicyService.record_usage`; once the policy
  refuses, :attr:`exhausted` is set and every later step returns ``budget_exceeded``
  without running. The spine then parks the job (T7: "then park").
* a step for another member or opportunity is refused (TM9);
* an optional ``guard`` runs before every step; the spine uses it to stop at once when
  the kill switch is engaged or the module is paused (H7);
* with a ``run_id``, each step's input tokens are also charged to the scheduled run's
  budget (``input_tokens_per_run``, T4). When that budget is refused, the policy layer
  itself pauses the apply module with ``budget_stop`` until the member's next local
  midnight (H7, which notifies the member; see :meth:`PolicyService.charge`), and the
  next step raises :class:`ModulePaused`, so the run stops without parking the job.
  The driver never pauses on its own: a second pause without the midnight expiry
  would replace it and keep apply stopped for good.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.config import ModelBudgetConfig
from snoozehire.contracts.driver import BrainDriver, StepResult, StepSpec, StepStatus, Usage
from snoozehire.contracts.errors import DriverError, ModulePaused
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PauseReason,
    PolicyDecision,
    PolicyRefusal,
    PolicyService,
)

__all__ = ["REVIEW_MAX_OUTPUT", "REVIEW_MAX_TURNS", "MeteredDriver"]

REVIEW_MAX_TURNS = 2
"""Turns a learning-loop review step may take past the T7 budget (:meth:`MeteredDriver.run_review`)."""
REVIEW_MAX_OUTPUT = 2_000
"""Output tokens such a review step may produce."""


class MeteredDriver:
    """Charges one application's model usage to the policy layer (T7)."""

    def __init__(
        self,
        inner: BrainDriver,
        policy: PolicyService,
        *,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        budgets: ModelBudgetConfig,
        known_portal: bool,
        guard: Callable[[], Awaitable[None]] | None = None,
        run_id: str | None = None,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self.guard = guard
        self.run_id = run_id
        self.run_stop: PolicyDecision | None = None
        self.member_id = member_id
        self.opportunity_id = opportunity_id
        self._budgets = budgets
        self.known_portal = known_portal
        self._max_turns = (
            budgets.max_turns_known_portal if known_portal else budgets.max_turns_unknown_portal
        )
        self._max_input = budgets.max_input_tokens_per_application
        self._max_output = budgets.max_output_tokens_per_application
        self.used: Usage = Usage()
        """Usage of this attempt only (run reports); earlier attempts are in the policy
        layer's counters, which :attr:`remaining_turns` and the clamps also respect."""
        self.refusal: PolicyDecision | None = None
        self.steps: list[StepResult] = []
        self._left: dict[BudgetKind, float] = {}
        self._synced = False

    @property
    def name(self) -> str:
        """Driver name for run reports."""
        return f"metered:{self._inner.name}"

    async def set_known_portal(self, known_portal: bool) -> None:
        """The job moved to another site mid-run (LinkedIn's "Apply on company website",
        B1): its T7 turn budget is the one for that site. The policy layer's headroom is
        read again under the new limit, so a cap reached under the old one is lifted."""
        self.known_portal = known_portal
        self._max_turns = (
            self._budgets.max_turns_known_portal
            if known_portal
            else self._budgets.max_turns_unknown_portal
        )
        if not self._synced:
            return  # the first model step syncs with the new limit
        decision = await self._policy.record_usage(
            self.member_id, self.opportunity_id, Usage(), known_portal=known_portal
        )
        self._left = dict(decision.remaining)
        self.refusal = None if decision.allowed else decision

    @property
    def exhausted(self) -> bool:
        """True once the policy layer refused more usage for this application."""
        return self.refusal is not None

    def _persisted_left(self, kind: BudgetKind, local: int) -> int:
        """``local`` capped by what the policy layer says is left (all attempts)."""
        left = self._left.get(kind)
        return local if left is None else min(local, max(int(left), 0))

    @property
    def remaining_turns(self) -> int:
        """Turns left of the T7 budget, counting earlier attempts of this application."""
        local = max(self._max_turns - self.used.turns, 0)
        return self._persisted_left(BudgetKind.LLM_TURNS_PER_APPLICATION, local)

    def _clamp(self, spec: StepSpec) -> StepSpec:
        update: dict[str, object] = {
            "max_turns": min(spec.max_turns, self.remaining_turns),
            # The engine serves no more tool calls than the application has turns left
            # (seen live: the CLI's own limit let a 38-turn step make 68 calls). Parallel
            # calls in one turn count one each, so this is never looser than the budget.
            "max_tool_calls": self.remaining_turns,
        }
        out_left = self._persisted_left(
            BudgetKind.OUTPUT_TOKENS_PER_APPLICATION, self._max_output - self.used.output_tokens
        )
        in_left = self._persisted_left(
            BudgetKind.INPUT_TOKENS_PER_APPLICATION,
            self._max_input - self.used.total_input_tokens,
        )
        update["max_output_tokens"] = max(1, min(spec.max_output_tokens or out_left, out_left))
        update["max_input_tokens"] = max(1, min(spec.max_input_tokens or in_left, in_left))
        return spec.model_copy(update=update)

    def _refused(self, detail: str) -> StepResult:
        return StepResult.failed(StepStatus.BUDGET_EXCEEDED, detail, usage=Usage())

    async def run(self, spec: StepSpec) -> StepResult:
        """Run ``spec`` within what is left of the application's budget."""
        if spec.member_id != self.member_id or spec.opportunity_id not in (
            None,
            self.opportunity_id,
        ):
            msg = "a metered driver only runs steps of its own member and opportunity (TM9)"
            raise DriverError(msg)
        if self.guard is not None:
            await self.guard()
        if self.run_stop is not None:
            raise ModulePaused(ModuleName.APPLY.value, PauseReason.BUDGET_STOP.value)
        if not self._synced:
            await self.sync()  # earlier attempts' usage counts too (T7)
        if self.refusal is not None:
            return self._refused(f"T7 budget exhausted: {self.refusal.detail}")
        if self.remaining_turns <= 0:
            detail = f"T7 turn budget of {self._max_turns} is used up"
            self.refusal = PolicyDecision(
                allowed=False, refusal=PolicyRefusal.CAP_REACHED, detail=detail
            )
            return self._refused(detail)
        spec = spec.model_copy(update={"opportunity_id": self.opportunity_id})
        result = await self._inner.run(self._clamp(spec))
        self.used = self.used + result.usage
        self.steps.append(result)
        decision = await self._policy.record_usage(
            self.member_id, self.opportunity_id, result.usage, known_portal=self.known_portal
        )
        self._left = dict(decision.remaining)
        if not decision.allowed:
            self.refusal = decision
        await self._charge_run(result.usage)
        return result

    async def run_review(self, spec: StepSpec) -> StepResult:
        """Run one small **tool-less** review step after the application's own steps,
        even when its turn budget is used up (the learning loop reviews stuck runs, which
        is exactly when the turns are gone). Only a step with no tools, at most
        :data:`REVIEW_MAX_TURNS` turns and :data:`REVIEW_MAX_OUTPUT` output tokens is
        accepted; the kill switch, a pause and a stopped run still refuse it, and its
        usage is recorded like any other step's."""
        if spec.tools or spec.max_turns > REVIEW_MAX_TURNS:
            msg = "only a tool-less review step of at most 2 turns may run past the T7 budget"
            raise DriverError(msg)
        if spec.member_id != self.member_id:
            msg = "a metered driver only runs steps of its own member (TM9)"
            raise DriverError(msg)
        if self.guard is not None:
            await self.guard()
        if self.run_stop is not None:
            raise ModulePaused(ModuleName.APPLY.value, PauseReason.BUDGET_STOP.value)
        limit = min(spec.max_output_tokens or REVIEW_MAX_OUTPUT, REVIEW_MAX_OUTPUT)
        spec = spec.model_copy(
            update={"opportunity_id": self.opportunity_id, "max_output_tokens": limit}
        )
        result = await self._inner.run(spec)
        self.used = self.used + result.usage
        self.steps.append(result)
        await self._policy.record_usage(
            self.member_id, self.opportunity_id, result.usage, known_portal=self.known_portal
        )
        await self._charge_run(result.usage)
        return result

    async def _charge_run(self, usage: Usage) -> None:
        """T4: charge the scheduled run's input-token budget; stop the run when refused.

        The refusal itself pauses apply until the member's next local midnight (the
        policy layer's T4 rule), so only the run is stopped here."""
        tokens = usage.total_input_tokens
        if self.run_id is None or tokens <= 0:
            return
        charge = BudgetCharge(
            kind=BudgetKind.INPUT_TOKENS_PER_RUN, amount=float(tokens), subject=self.run_id
        )
        decision = await self._policy.charge(self.member_id, ModuleName.APPLY, [charge])
        if not decision.allowed and decision.refusal is PolicyRefusal.CAP_REACHED:
            self.run_stop = decision

    async def sync(self) -> bool:
        """Read the application's persisted T7 counters (a resumed workflow's earlier
        usage was recorded by a previous attempt or process) and whether it is already
        over budget. Returns False when the policy layer refuses more usage; a job
        exactly at its turn cap may still apply without a model (tier 1), but no model
        step can start (:meth:`run`)."""
        self._synced = True
        if self.refusal is not None:
            return False
        decision = await self._policy.record_usage(
            self.member_id, self.opportunity_id, Usage(), known_portal=self.known_portal
        )
        self._left = dict(decision.remaining)
        if not decision.allowed:
            self.refusal = decision
        return decision.allowed
