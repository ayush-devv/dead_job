"""The brain driver contract and a scripted fake (ADR-0001, ADR-0003, ADR-0007, T4, T5, T7).

The engine never calls a model directly. It describes one model step as a
:class:`StepSpec` (instructions, data, the skills to load, the engine tools allowed,
the output schema, the model tier and the T7 budget) and hands it to a
:class:`BrainDriver`, which returns a :class:`StepResult` with structured output and
usage.

* ``ClaudeCodeDriver`` (spine module) runs one fresh headless ``claude -p`` per step
  with the member's own token, a clean config, ``--tools`` limited to the engine MCP
  tools, ``--strict-mcp-config``, ``--max-turns`` and ``--output-format json``.
* :class:`FakeDriver` (here) returns scripted results, so every module and the
  end-to-end tests run without any real LLM call (BUILD_BRIEF rule 2).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, Self, cast, runtime_checkable

from jsonschema import Draft202012Validator
from jsonschema import validate as validate_json_schema
from jsonschema.exceptions import ValidationError as SchemaValidationError
from pydantic import BaseModel, Field, JsonValue, NonNegativeFloat, NonNegativeInt, ValidationError

from ._base import ContractModel, MemberId, OpportunityId
from .errors import DriverError, InvalidStepOutput

__all__ = [
    "BrainDriver",
    "FakeDriver",
    "ModelTier",
    "ProcessResult",
    "ProcessRunner",
    "Responder",
    "ScriptExhausted",
    "ScriptItem",
    "StepKind",
    "StepResult",
    "StepSpec",
    "StepStatus",
    "Usage",
]


class StepKind(StrEnum):
    """The kinds of model step the engine runs (C1, C3, C4, C9, D2, E3, O3, O6, B2)."""

    JD_EXTRACT = "jd_extract"
    TAILOR = "tailor"
    EVALUATE = "evaluate"
    COVER_LETTER = "cover_letter"
    APPLY = "apply"
    CLASSIFY_POST = "classify_post"
    CLASSIFY_MAIL = "classify_mail"
    CLASSIFY_REPLY = "classify_reply"
    DRAFT_OUTREACH = "draft_outreach"
    EXTRACT_RESUME = "extract_resume"
    GENERIC = "generic"


class ModelTier(StrEnum):
    """Model choice per step: cheap for classifying, strong for tailoring (T5)."""

    CHEAP = "cheap"
    STANDARD = "standard"
    STRONG = "strong"


class Usage(ContractModel):
    """Model usage of one step or a sum of steps (T4, T7)."""

    input_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0
    cache_read_input_tokens: NonNegativeInt = 0
    cache_creation_input_tokens: NonNegativeInt = 0
    turns: NonNegativeInt = 0
    cost_usd: NonNegativeFloat = Field(
        default=0.0, description="Client-side API-equivalent estimate, not a bill."
    )
    duration_ms: NonNegativeInt = 0

    @property
    def total_input_tokens(self) -> int:
        """Input tokens including cache reads and writes (the T7 input budget)."""
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=(
                self.cache_creation_input_tokens + other.cache_creation_input_tokens
            ),
            turns=self.turns + other.turns,
            cost_usd=self.cost_usd + other.cost_usd,
            duration_ms=self.duration_ms + other.duration_ms,
        )


class StepSpec(ContractModel):
    """Everything a driver needs to run one model step (ADR-0001, ADR-0007, T7).

    ``tools`` empty means a tool-less run (classification and reading runs, ADR-0007).
    Values under ``untrusted_keys`` in ``input`` are untrusted text (pages, posts,
    emails, JDs); drivers must present them as data, never as instructions (S3).
    """

    kind: StepKind
    name: str = Field(min_length=1, max_length=128, description="e.g. 'tailor.v1'.")
    member_id: MemberId
    opportunity_id: OpportunityId | None = None
    instructions: str = Field(min_length=1)
    input: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    untrusted_keys: list[str] = Field(default_factory=list[str])
    skills: list[str] = Field(default_factory=list[str])
    tools: list[str] = Field(default_factory=list[str])
    output_schema: dict[str, JsonValue] | None = None
    model_tier: ModelTier = ModelTier.STANDARD
    max_turns: int = Field(default=15, ge=1, le=200)
    max_tool_calls: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Engine tool calls the run is served at most (T7): the turns left of the "
            "application's budget, set by the metered driver. The engine enforces it "
            "itself; None: no cap beyond max_turns."
        ),
    )
    max_input_tokens: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    timeout_s: float = Field(default=600.0, gt=0)

    @staticmethod
    def schema_for(model: type[BaseModel]) -> dict[str, JsonValue]:
        """Return the JSON schema of ``model`` for use as ``output_schema``."""
        return cast("dict[str, JsonValue]", model.model_json_schema())


class StepStatus(StrEnum):
    """How a step ended."""

    OK = "ok"
    ERROR = "error"
    MAX_TURNS = "max_turns"
    BUDGET_EXCEEDED = "budget_exceeded"
    INVALID_OUTPUT = "invalid_output"
    TIMEOUT = "timeout"


class StepResult(ContractModel):
    """The outcome of one model step: structured output plus usage (T4, T7)."""

    status: StepStatus
    output: dict[str, JsonValue] | None = None
    text: str = ""
    usage: Usage = Field(default_factory=Usage)
    error: str | None = None
    session_id: str | None = None
    kind: StepKind | None = None
    name: str | None = None

    @property
    def succeeded(self) -> bool:
        """True when the step finished normally."""
        return self.status is StepStatus.OK

    @classmethod
    def ok(
        cls,
        output: dict[str, JsonValue] | BaseModel | None = None,
        *,
        text: str = "",
        usage: Usage | None = None,
    ) -> StepResult:
        """Build a successful result; a pydantic model is dumped to JSON-safe data."""
        data = (
            cast("dict[str, JsonValue]", output.model_dump(mode="json"))
            if isinstance(output, BaseModel)
            else output
        )
        return cls(status=StepStatus.OK, output=data, text=text, usage=usage or Usage(turns=1))

    @classmethod
    def failed(cls, status: StepStatus, error: str, *, usage: Usage | None = None) -> StepResult:
        """Build a failed result."""
        if status is StepStatus.OK:
            msg = "failed() needs a non-OK status"
            raise ValueError(msg)
        return cls(status=status, error=error, usage=usage or Usage(turns=1))

    def parse[M: BaseModel](self, model: type[M]) -> M:
        """Validate ``output`` into ``model`` or raise :class:`InvalidStepOutput`."""
        if not self.succeeded or self.output is None:
            msg = f"step {self.name or self.kind} has no usable output (status={self.status.value})"
            raise InvalidStepOutput(msg)
        try:
            return model.model_validate(self.output)
        except ValidationError as exc:
            msg = f"step {self.name or self.kind} output does not match {model.__name__}: {exc}"
            raise InvalidStepOutput(msg) from exc


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """What a finished (or killed) ``claude -p`` child process produced (ADR-0001)."""

    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


@runtime_checkable
class ProcessRunner(Protocol):
    """Runs one child process for the driver: a local subprocess on a laptop, the
    member's worker supervisor in server mode (ADR-0011); tests substitute a fake."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        stdin: str,
        timeout_s: float,
    ) -> ProcessResult:
        """Run ``argv`` to completion or until ``timeout_s``, then kill it."""
        ...


@runtime_checkable
class BrainDriver(Protocol):
    """Runs one model step (ADR-0001). Implementations: ClaudeCodeDriver, FakeDriver.

    A driver reports failures through :attr:`StepResult.status`; it raises only
    :class:`DriverError` for problems that make the driver itself unusable.
    """

    @property
    def name(self) -> str:
        """Short driver name for logs and run reports."""
        ...

    async def run(self, spec: StepSpec) -> StepResult:
        """Run ``spec`` in a fresh context and return its result."""
        ...


class ScriptExhausted(DriverError):
    """:class:`FakeDriver` was asked for a step it has no scripted result for."""

    code = "script_exhausted"


type Responder = Callable[[StepSpec], StepResult]
"""Computes a result from the spec (for tests that need to inspect the input)."""

type ScriptItem = StepResult | Responder


class FakeDriver:
    """A scripted :class:`BrainDriver` for tests: no model, no network (BUILD_BRIEF rule 2).

    Results are taken, in order, from the first non-empty queue of: the queue for the
    step's ``name``, the queue for its ``kind``, then the default queue. A queued item
    is either a :class:`StepResult` or a :data:`Responder` callable.

    Like the real driver it enforces the spec: more turns than ``max_turns`` gives
    ``MAX_TURNS``, more output tokens than ``max_output_tokens`` or input tokens than
    ``max_input_tokens`` gives ``BUDGET_EXCEEDED`` (T7), and output that does not match
    ``output_schema`` gives ``INVALID_OUTPUT``.
    """

    def __init__(self, script: Iterable[ScriptItem] = (), *, validate_output: bool = True) -> None:
        self._default: deque[ScriptItem] = deque(script)
        self._by_name: dict[str, deque[ScriptItem]] = {}
        self._by_kind: dict[StepKind, deque[ScriptItem]] = {}
        self._validate_output = validate_output
        self.calls: list[StepSpec] = []
        self.total_usage: Usage = Usage()

    @property
    def name(self) -> str:
        """Driver name used in run reports."""
        return "fake"

    def queue(
        self, *items: ScriptItem, kind: StepKind | None = None, name: str | None = None
    ) -> Self:
        """Append scripted results for a step name, a step kind, or the default queue."""
        if kind is not None and name is not None:
            msg = "queue() takes kind or name, not both"
            raise ValueError(msg)
        if name is not None:
            self._by_name.setdefault(name, deque()).extend(items)
        elif kind is not None:
            self._by_kind.setdefault(kind, deque()).extend(items)
        else:
            self._default.extend(items)
        return self

    @property
    def remaining(self) -> int:
        """How many scripted results have not been used yet."""
        return (
            len(self._default)
            + sum(len(q) for q in self._by_name.values())
            + sum(len(q) for q in self._by_kind.values())
        )

    def assert_exhausted(self) -> None:
        """Fail the test if scripted results were left unused."""
        if self.remaining:
            msg = f"FakeDriver has {self.remaining} unused scripted result(s)"
            raise AssertionError(msg)

    def _next(self, spec: StepSpec) -> ScriptItem:
        for q in (self._by_name.get(spec.name), self._by_kind.get(spec.kind), self._default):
            if q:
                return q.popleft()
        msg = f"no scripted result for step {spec.name!r} (kind={spec.kind.value})"
        raise ScriptExhausted(msg)

    async def run(self, spec: StepSpec) -> StepResult:
        """Return the next scripted result for ``spec``, enforcing its limits."""
        self.calls.append(spec)
        item = self._next(spec)
        result = item if isinstance(item, StepResult) else item(spec)
        result = result.model_copy(update={"kind": spec.kind, "name": spec.name})
        result = self._enforce(spec, result)
        self.total_usage = self.total_usage + result.usage
        return result

    def _enforce(self, spec: StepSpec, result: StepResult) -> StepResult:
        usage = result.usage
        if usage.turns > spec.max_turns:
            return result.model_copy(
                update={
                    "status": StepStatus.MAX_TURNS,
                    "output": None,
                    "error": f"used {usage.turns} turns, max_turns is {spec.max_turns}",
                }
            )
        if spec.max_output_tokens is not None and usage.output_tokens > spec.max_output_tokens:
            return result.model_copy(
                update={
                    "status": StepStatus.BUDGET_EXCEEDED,
                    "output": None,
                    "error": f"output tokens {usage.output_tokens} > {spec.max_output_tokens}",
                }
            )
        if spec.max_input_tokens is not None and usage.total_input_tokens > spec.max_input_tokens:
            return result.model_copy(
                update={
                    "status": StepStatus.BUDGET_EXCEEDED,
                    "output": None,
                    "error": f"input tokens {usage.total_input_tokens} > {spec.max_input_tokens}",
                }
            )
        if self._validate_output and result.succeeded and spec.output_schema is not None:
            problem = _schema_problem(spec.output_schema, result.output)
            if problem is not None:
                return result.model_copy(
                    update={"status": StepStatus.INVALID_OUTPUT, "error": problem}
                )
        return result


def _schema_problem(
    schema: dict[str, JsonValue], output: dict[str, JsonValue] | None
) -> str | None:
    if output is None:
        return "step declared an output_schema but returned no output"
    try:
        validate_json_schema(output, schema, cls=Draft202012Validator)
    except SchemaValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path) or "<root>"
        return f"output does not match schema at {where}: {exc.message}"
    return None
