"""The policy layer, end to end (BUILD_BRIEF section 5, R1, S1, H7): the kill switch
stops everything, and caps refuse, both at the job's plan step and at the gated submit
itself."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable

import pytest
from testbed.catalog import Scenario

from snoozehire.contracts.config import CapsConfig
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult, StepSpec
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PauseReason,
)
from snoozehire.spine.workflow import JobRunReport, JobRunStatus, JobWorkflow
from tests.e2e.conftest import MEMBER, World

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


class HookedDriver:
    """The scripted driver, running ``hook`` (async) right after one step kind."""

    def __init__(
        self, inner: FakeDriver, kind: StepKind, hook: Callable[[], Awaitable[None]]
    ) -> None:
        self.inner = inner
        self._kind = kind
        self._hook = hook

    @property
    def name(self) -> str:
        return self.inner.name

    async def run(self, spec: StepSpec) -> StepResult:
        result = await self.inner.run(spec)
        if spec.kind is self._kind:
            await self._hook()
        return result


async def run_with(world: World, driver: HookedDriver, opportunity_id: str) -> JobRunReport:
    """Run the job workflow with ``driver`` in place of the engine's driver."""
    services = dataclasses.replace(world.engine.services, driver=driver)
    return await JobWorkflow(services).run(MEMBER, opportunity_id)


# --------------------------------------------------------------------------- kill switch (H7)


async def test_engaged_kill_switch_stops_before_anything_happens(world: World) -> None:
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()
    await world.engine.policy.kill_switch.engage(
        member_id=None, reason="admin stop", actor="admin:root"
    )

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.STOPPED, result.model_dump_json()
    assert world.driver.calls == []  # no model step ran
    assert world.attempts() == 0
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SCREENED_ELIGIBLE

    # Released, the same job runs normally and submits exactly once.
    await world.engine.policy.kill_switch.release(member_id=None, actor="admin:root")
    result = await world.run(opp.id)
    assert result.status is JobRunStatus.SUBMITTED, result.model_dump_json()
    assert world.accepted() == 1


async def test_kill_switch_pressed_mid_run_stops_before_the_next_step(world: World) -> None:
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()

    async def press_stop() -> None:
        await world.engine.policy.kill_switch.engage(
            member_id=MEMBER, reason="member pressed stop", actor=f"member:{MEMBER}"
        )

    result = await run_with(world, HookedDriver(world.driver, StepKind.TAILOR, press_stop), opp.id)

    assert result.status is JobRunStatus.STOPPED, result.model_dump_json()
    kinds = [spec.kind for spec in world.driver.calls]
    assert kinds == [StepKind.JD_EXTRACT, StepKind.TAILOR]  # the evaluator never ran
    assert world.attempts() == 0
    assert world.testbed.state.sent_emails() == []
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) is None


async def test_paused_apply_module_does_not_apply(world: World) -> None:
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()
    await world.engine.policy.pause(MEMBER, ModuleName.APPLY, PauseReason.MANUAL, "vacation")

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.STOPPED, result.model_dump_json()
    assert world.driver.calls == []
    assert world.attempts() == 0


# --------------------------------------------------------------------------- caps (S1)


async def test_daily_cap_refuses_the_next_application_before_any_model_call(
    world: World,
) -> None:
    world.configure(caps=CapsConfig(applications_per_day=1))
    first = await world.eligible(Scenario.STANDARD)
    world.script_prepare()
    assert (await world.run(first.id)).status is JobRunStatus.SUBMITTED
    calls = len(world.driver.calls)

    second = await world.eligible(Scenario.INJECTION)
    result = await world.run(second.id)

    assert result.status is JobRunStatus.DEFERRED, result.model_dump_json()
    assert "applications_per_day" in result.detail
    assert len(world.driver.calls) == calls  # refused before tailoring (no tokens spent)
    assert world.accepted() == 1
    stored = await world.engine.store.get(MEMBER, second.id)
    assert stored is not None
    assert stored.state is LifecycleState.SCREENED_ELIGIBLE  # still eligible for tomorrow


async def test_gated_submit_enforces_the_cap_itself(world: World) -> None:
    """The plan step's check passed, then another worker used the last slot while this
    job was tailoring: ``submit_application`` re-authorises and refuses (S1, R1)."""
    world.configure(caps=CapsConfig(applications_per_day=1))
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()

    async def use_the_last_slot() -> None:
        decision = await world.engine.policy.charge(
            MEMBER, ModuleName.APPLY, [BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY)]
        )
        assert decision.allowed

    driver = HookedDriver(world.driver, StepKind.EVALUATE, use_the_last_slot)
    result = await run_with(world, driver, opp.id)

    assert result.status in {JobRunStatus.PARKED, JobRunStatus.FAILED}, result.model_dump_json()
    assert world.accepted() == 0
    assert world.attempts() == 0  # Submit was never pressed
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) is None  # nothing consumed
