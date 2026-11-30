"""Shared plumbing for the resume module's model steps (ADR-0001, ADR-0007, T5, T7).

Every model step this module defines is **tool-less** (``tools=[]``, ADR-0007 control
4): JD extraction, tailoring, evaluation and cover letters only read data and return
structured output. Untrusted text (JD, company "About") is listed under
``untrusted_keys`` so the driver presents it as data, never as instructions (S3).

:func:`run_step` runs a :class:`~snoozehire.contracts.driver.StepSpec` and turns every
non-OK :class:`~snoozehire.contracts.driver.StepStatus` into a specific engine error, so
the spine can tell a budget stop from a broken output (BF9: an error is never a score).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, cast

from pydantic import BaseModel, JsonValue
from pydantic_core import to_jsonable_python

from snoozehire.contracts.config import ModelBudgetConfig
from snoozehire.contracts.driver import (
    BrainDriver,
    ModelTier,
    StepKind,
    StepResult,
    StepSpec,
    StepStatus,
    Usage,
)
from snoozehire.contracts.errors import BudgetExceeded, DriverError, InvalidStepOutput
from snoozehire.contracts.policy import BudgetKind

__all__ = [
    "DEFAULT_BUDGETS",
    "SKILLS",
    "StepBudget",
    "StepFailed",
    "build_spec",
    "run_step",
]

SKILLS: Final[dict[StepKind, tuple[str, ...]]] = {
    StepKind.JD_EXTRACT: ("jd-extraction",),
    StepKind.TAILOR: ("tailoring-rules",),
    StepKind.EVALUATE: ("recruiter-rubric",),
    StepKind.COVER_LETTER: ("tailoring-rules", "cover-letter"),
    StepKind.EXTRACT_RESUME: ("resume-import",),
}
"""Know-how skills each step loads (ADR-0003). The deploy module ships these files."""


@dataclass(frozen=True, slots=True)
class StepBudget:
    """Per-step limits handed to the driver (T7)."""

    max_turns: int
    max_output_tokens: int
    max_input_tokens: int
    timeout_s: float = 300.0
    tier: ModelTier = ModelTier.STANDARD

    def capped(self, config: ModelBudgetConfig | None) -> StepBudget:
        """This budget, never above the member's per-application budgets (T7)."""
        if config is None:
            return self
        return StepBudget(
            max_turns=min(self.max_turns, config.max_turns_known_portal),
            max_output_tokens=min(self.max_output_tokens, config.max_output_tokens_per_application),
            max_input_tokens=min(self.max_input_tokens, config.max_input_tokens_per_application),
            timeout_s=self.timeout_s,
            tier=self.tier,
        )


DEFAULT_BUDGETS: Final[dict[StepKind, StepBudget]] = {
    StepKind.JD_EXTRACT: StepBudget(2, 6_000, 60_000, 180.0, ModelTier.CHEAP),
    StepKind.TAILOR: StepBudget(3, 12_000, 120_000, 300.0, ModelTier.STRONG),
    StepKind.EVALUATE: StepBudget(2, 6_000, 60_000, 180.0, ModelTier.STANDARD),
    StepKind.COVER_LETTER: StepBudget(3, 6_000, 100_000, 300.0, ModelTier.STANDARD),
    StepKind.EXTRACT_RESUME: StepBudget(3, 16_000, 80_000, 300.0, ModelTier.STANDARD),
}
"""Defaults per step: cheap model for extraction, strong for tailoring (T5).

Output limits are sized for real postings: on the first live run (1 December 2026) a
real JD's extraction used 2,084 output tokens against the old 2,000 limit, which was
sized on the short testbed JDs. The member's per-application budget still caps every
step (:meth:`StepBudget.capped`), so it stays the cost guard."""


class StepFailed(DriverError):
    """A model step ended with an error or a timeout (BF9: retriable, never a score)."""

    code = "step_failed"

    def __init__(self, name: str, status: StepStatus, detail: str = "") -> None:
        super().__init__(f"step {name} ended with {status.value}: {detail}".rstrip(": "))
        self.status = status


def build_spec(
    *,
    kind: StepKind,
    name: str,
    member_id: str,
    opportunity_id: str | None,
    instructions: str,
    data: Mapping[str, object],
    untrusted_keys: list[str],
    output_model: type[BaseModel],
    budget: StepBudget,
) -> StepSpec:
    """A tool-less step spec with an output schema and T7 limits (ADR-0007).

    ``data`` may hold pydantic models and enums; it is converted to JSON-safe values.
    """
    missing = [k for k in untrusted_keys if k not in data]
    if missing:
        msg = f"untrusted keys {missing} are not in the step input"
        raise ValueError(msg)
    return StepSpec(
        kind=kind,
        name=name,
        member_id=member_id,
        opportunity_id=opportunity_id,
        instructions=instructions,
        input=cast("dict[str, JsonValue]", to_jsonable_python(dict(data))),
        untrusted_keys=untrusted_keys,
        skills=list(SKILLS.get(kind, ())),
        tools=[],
        output_schema=StepSpec.schema_for(output_model),
        model_tier=budget.tier,
        max_turns=budget.max_turns,
        max_input_tokens=budget.max_input_tokens,
        max_output_tokens=budget.max_output_tokens,
        timeout_s=budget.timeout_s,
    )


def _raise_for(spec: StepSpec, result: StepResult) -> None:
    usage = result.usage
    detail = result.error or ""
    if result.status is StepStatus.MAX_TURNS:
        raise BudgetExceeded(
            BudgetKind.LLM_TURNS_PER_APPLICATION,
            limit=spec.max_turns,
            used=usage.turns,
            detail=spec.name,
        )
    if result.status is StepStatus.BUDGET_EXCEEDED:
        if spec.max_output_tokens is not None and usage.output_tokens > spec.max_output_tokens:
            raise BudgetExceeded(
                BudgetKind.OUTPUT_TOKENS_PER_APPLICATION,
                limit=spec.max_output_tokens,
                used=usage.output_tokens,
                detail=spec.name,
            )
        raise BudgetExceeded(
            BudgetKind.INPUT_TOKENS_PER_APPLICATION,
            limit=float(spec.max_input_tokens or 0),
            used=usage.total_input_tokens,
            detail=spec.name,
        )
    if result.status is StepStatus.INVALID_OUTPUT:
        msg = f"step {spec.name} returned invalid output: {detail}"
        raise InvalidStepOutput(msg)
    raise StepFailed(spec.name, result.status, detail)


async def run_step[M: BaseModel](
    driver: BrainDriver, spec: StepSpec, model: type[M]
) -> tuple[M, Usage]:
    """Run ``spec`` and validate its output into ``model``.

    Raises :class:`BudgetExceeded` (turns or tokens, T7), :class:`InvalidStepOutput`
    (schema mismatch) or :class:`StepFailed` (error, timeout).
    """
    result = await driver.run(spec)
    if not result.succeeded:
        _raise_for(spec, result)
    return result.parse(model), result.usage
