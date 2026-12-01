"""The step-runner seam between workflow logic and the durable engine (ADR-0003, H3).

Workflow code (the job workflow, the ATS loop) never imports DBOS. It wraps each unit
of work in :meth:`StepRunner.run` with a stable name. A durable runner checkpoints the
JSON result, so after a crash a replay returns the stored result instead of redoing
the work (H3: "without redoing finished steps"). Steps are still **at-least-once**: a
step that crashed half-way runs again, so side effects inside steps rely on the policy
layer's idempotency keys (R1), never on the step runner.

Results are JSON-safe dicts so every backend can store them; callers re-validate them
into models.

* :class:`InlineStepRunner`: no checkpointing (tests, and the fallback spine that
  resumes from the stored opportunity state instead, ADR-0003 option A).
* :class:`MemoryStepRunner`: checkpoints in a dict, to test replay semantics.
* ``DbosStepRunner`` (``snoozehire.spine.dbos_runtime``): ``DBOS.run_step_async``.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any, Literal, NoReturn, Protocol, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict, JsonValue

from snoozehire.contracts.errors import (
    InvalidTransition,
    KillSwitchEngaged,
    MemberScopeViolation,
    ModulePaused,
    NotFound,
    Parked,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import ParkInfo
from snoozehire.live import LiveBoard

__all__ = [
    "InlineStepRunner",
    "JsonDict",
    "LiveStepRunner",
    "MemoryStepRunner",
    "RetryLater",
    "SkipJob",
    "StepFailure",
    "StepFn",
    "StepRunner",
    "run_guarded",
]

type JsonDict = dict[str, JsonValue]
type StepFn = Callable[[], Coroutine[Any, Any, JsonDict]]

_FAILURE = "__step_failure__"


class SkipJob(SnoozeHireError):
    """Nothing to do for this job now (already submitted, gone, not eligible)."""

    code = "skip_job"


class RetryLater(SnoozeHireError):
    """A transient failure; leave the job as it is so a later run retries (BF9)."""

    code = "retry_later"


class StepFailure(BaseModel):
    """A domain failure inside a step, stored as data so every backend can checkpoint it.

    Contract errors carry structured fields (a park reason, a module) that do not
    survive generic exception pickling, so steps return this instead of raising and
    the workflow body raises the matching error again (:func:`run_guarded`).
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["parked", "kill_switch", "paused", "skip", "retry"]
    message: str = ""
    park: ParkInfo | None = None
    module: str = ""
    reason: str = ""


def _capture(exc: SnoozeHireError) -> StepFailure:
    if isinstance(exc, Parked):
        return StepFailure(kind="parked", message=exc.message, park=exc.info)
    if isinstance(exc, KillSwitchEngaged):
        return StepFailure(kind="kill_switch", message=exc.message, reason=exc.reason)
    if isinstance(exc, ModulePaused):
        return StepFailure(kind="paused", message=exc.message, module=exc.module, reason=exc.reason)
    if isinstance(exc, SkipJob | NotFound | InvalidTransition | MemberScopeViolation):
        return StepFailure(kind="skip", message=exc.message)
    return StepFailure(kind="retry", message=f"{exc.code}: {exc.message}")


def _rethrow(failure: StepFailure) -> NoReturn:
    if failure.kind == "parked" and failure.park is not None:
        park = failure.park
        raise Parked(park.reason, park.detail, action=park.action, step=park.step)
    if failure.kind == "kill_switch":
        raise KillSwitchEngaged(failure.reason)
    if failure.kind == "paused":
        raise ModulePaused(failure.module, failure.reason)
    if failure.kind == "skip":
        raise SkipJob(failure.message)
    raise RetryLater(failure.message)


async def run_guarded(runner: StepRunner, name: str, fn: StepFn) -> JsonDict:
    """Run a step whose engine errors are checkpointed as :class:`StepFailure` data and
    raised again here, outside the step, identically on every replay."""

    async def wrapped() -> JsonDict:
        try:
            return await fn()
        except SnoozeHireError as exc:
            return {_FAILURE: cast("JsonValue", _capture(exc).model_dump(mode="json"))}

    data = await runner.run(name, wrapped)
    if _FAILURE in data:
        _rethrow(StepFailure.model_validate(data[_FAILURE]))
    return data


@runtime_checkable
class StepRunner(Protocol):
    """Runs one named unit of workflow work, possibly checkpointing its result."""

    async def run(self, name: str, fn: StepFn) -> JsonDict:
        """Run ``fn`` (or return its stored result on replay)."""
        ...


class InlineStepRunner:
    """Runs every step directly; nothing is stored."""

    def __init__(self) -> None:
        self.names: list[str] = []

    async def run(self, name: str, fn: StepFn) -> JsonDict:
        """Run ``fn`` now."""
        self.names.append(name)
        return await fn()


class MemoryStepRunner:
    """Checkpoints results by step name in memory, like a durable runner replaying a
    workflow. Reuse the same ``checkpoints`` dict across "restarts"."""

    def __init__(self, checkpoints: dict[str, JsonDict] | None = None) -> None:
        self.checkpoints: dict[str, JsonDict] = {} if checkpoints is None else checkpoints
        self.executed: list[str] = []
        self.replayed: list[str] = []

    async def run(self, name: str, fn: StepFn) -> JsonDict:
        """Return the stored result for ``name`` or run and store it."""
        if name in self.checkpoints:
            self.replayed.append(name)
            return self.checkpoints[name]
        result = await fn()
        self.executed.append(name)
        self.checkpoints[name] = result
        return result


class LiveStepRunner:
    """Wraps a runner and tells the console's live view each step's start and end.

    The inner runner does the work under the same name with the same function, so a
    durable runner checkpoints and replays exactly as without the wrapper; its result
    or exception passes through unchanged. Only the step name, an outcome and a résumé
    round's ATS score are published (never the result itself, which can hold résumé
    text). Publishing never raises (:class:`~snoozehire.live.LiveBoard`)."""

    def __init__(
        self, inner: StepRunner, board: LiveBoard, member_id: str, opportunity_id: str
    ) -> None:
        self._inner = inner
        self._board = board
        self._member = member_id
        self._opportunity = opportunity_id

    async def run(self, name: str, fn: StepFn) -> JsonDict:
        """Run ``fn`` through the inner runner, publishing its start and end."""
        self._board.publish(self._member, self._opportunity, "stage", name, "started")
        try:
            data = await self._inner.run(name, fn)
        except BaseException:
            self._board.publish(self._member, self._opportunity, "stage", name, "failed")
            raise
        failed = _FAILURE in data or "error" in data
        score = data.get("combined_score") if name.startswith("ats_round_") else None
        self._board.publish(
            self._member,
            self._opportunity,
            "stage",
            name,
            "failed" if failed else "ok",
            score=score if isinstance(score, int | float) else None,
        )
        return data
