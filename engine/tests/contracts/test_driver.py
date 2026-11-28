"""Contract tests for the brain driver contract and the scripted FakeDriver (ADR-0001, T7)."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from snoozehire.contracts.driver import (
    BrainDriver,
    FakeDriver,
    ScriptExhausted,
    StepKind,
    StepResult,
    StepSpec,
    StepStatus,
    Usage,
)
from snoozehire.contracts.errors import DriverError, InvalidStepOutput


class Verdict(BaseModel):
    label: str
    score: float


def _spec(
    kind: StepKind = StepKind.CLASSIFY_POST, name: str = "classify_post.v1", **extra: object
) -> StepSpec:
    data: dict[str, object] = {
        "kind": kind,
        "name": name,
        "member_id": "asha",
        "instructions": "Classify the post.",
    }
    data.update(extra)
    return StepSpec.model_validate(data)


def test_fake_driver_is_a_brain_driver() -> None:
    driver: BrainDriver = FakeDriver()
    assert isinstance(driver, BrainDriver)
    assert driver.name == "fake"


async def test_returns_scripted_results_in_order() -> None:
    driver = FakeDriver([StepResult.ok({"n": 1}), StepResult.ok({"n": 2})])
    first = await driver.run(_spec())
    second = await driver.run(_spec())
    assert first.output == {"n": 1}
    assert second.output == {"n": 2}
    assert first.kind is StepKind.CLASSIFY_POST
    assert first.name == "classify_post.v1"
    assert len(driver.calls) == 2
    driver.assert_exhausted()


async def test_queue_by_name_then_kind_then_default() -> None:
    driver = FakeDriver([StepResult.ok({"from": "default"})])
    driver.queue(StepResult.ok({"from": "kind"}), kind=StepKind.TAILOR)
    driver.queue(StepResult.ok({"from": "name"}), name="tailor.v2")

    by_name = await driver.run(_spec(StepKind.TAILOR, "tailor.v2"))
    by_kind = await driver.run(_spec(StepKind.TAILOR, "tailor.v1"))
    default = await driver.run(_spec(StepKind.TAILOR, "tailor.v1"))
    assert [r.output for r in (by_name, by_kind, default)] == [
        {"from": "name"},
        {"from": "kind"},
        {"from": "default"},
    ]


async def test_exhausted_script_raises() -> None:
    driver = FakeDriver()
    with pytest.raises(ScriptExhausted):
        await driver.run(_spec())
    assert issubclass(ScriptExhausted, DriverError)


async def test_responder_sees_the_spec() -> None:
    def respond(spec: StepSpec) -> StepResult:
        return StepResult.ok({"echo": spec.input["text"]})

    driver = FakeDriver([respond])
    result = await driver.run(_spec(input={"text": "hiring backend devs"}, untrusted_keys=["text"]))
    assert result.output == {"echo": "hiring backend devs"}


async def test_enforces_max_turns() -> None:
    driver = FakeDriver([StepResult.ok({"x": 1}, usage=Usage(turns=16))])
    result = await driver.run(_spec(max_turns=15))
    assert result.status is StepStatus.MAX_TURNS
    assert result.output is None
    assert not result.succeeded


async def test_enforces_token_budgets() -> None:
    driver = FakeDriver(
        [
            StepResult.ok({"x": 1}, usage=Usage(turns=1, output_tokens=30_000)),
            StepResult.ok(
                {"x": 1}, usage=Usage(turns=1, input_tokens=10, cache_read_input_tokens=100)
            ),
        ]
    )
    out = await driver.run(_spec(max_output_tokens=25_000))
    inp = await driver.run(_spec(max_input_tokens=50))
    assert out.status is StepStatus.BUDGET_EXCEEDED
    assert inp.status is StepStatus.BUDGET_EXCEEDED


async def test_validates_output_against_schema() -> None:
    schema = StepSpec.schema_for(Verdict)
    driver = FakeDriver(
        [StepResult.ok({"label": "hiring", "score": 0.9}), StepResult.ok({"label": 3})]
    )
    good = await driver.run(_spec(output_schema=schema))
    bad = await driver.run(_spec(output_schema=schema))
    assert good.parse(Verdict) == Verdict(label="hiring", score=0.9)
    assert bad.status is StepStatus.INVALID_OUTPUT
    assert bad.error is not None
    with pytest.raises(InvalidStepOutput):
        bad.parse(Verdict)


async def test_validation_can_be_disabled() -> None:
    driver = FakeDriver([StepResult.ok({"label": 3})], validate_output=False)
    result = await driver.run(_spec(output_schema=StepSpec.schema_for(Verdict)))
    assert result.succeeded


async def test_usage_is_accumulated() -> None:
    driver = FakeDriver(
        [
            StepResult.ok(
                {}, usage=Usage(turns=2, input_tokens=100, output_tokens=10, cost_usd=0.01)
            ),
            StepResult.failed(StepStatus.ERROR, "boom", usage=Usage(turns=1, input_tokens=5)),
        ]
    )
    await driver.run(_spec())
    failed = await driver.run(_spec())
    assert failed.status is StepStatus.ERROR
    assert driver.total_usage.turns == 3
    assert driver.total_usage.input_tokens == 105
    assert driver.total_usage.total_input_tokens == 105


def test_ok_accepts_a_model_and_failed_needs_an_error_status() -> None:
    result = StepResult.ok(Verdict(label="x", score=1.0))
    assert result.output == {"label": "x", "score": 1.0}
    assert result.usage.turns == 1
    with pytest.raises(ValueError, match="non-OK"):
        StepResult.failed(StepStatus.OK, "nope")


def test_assert_exhausted_reports_leftovers() -> None:
    driver = FakeDriver([StepResult.ok({})])
    assert driver.remaining == 1
    with pytest.raises(AssertionError):
        driver.assert_exhausted()


def test_queue_rejects_kind_and_name_together() -> None:
    with pytest.raises(ValueError, match="kind or name"):
        FakeDriver().queue(StepResult.ok({}), kind=StepKind.TAILOR, name="tailor.v1")


def test_step_spec_limits() -> None:
    with pytest.raises(ValueError, match="max_turns"):
        _spec(max_turns=0)
