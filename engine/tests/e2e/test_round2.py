"""Review round 2, end to end on the testbed with the tier-1 adapter (BUILD_BRIEF 5):

* H4/H6: a dry run, and a run held because auto-submit is off, never send a step, so
  the hidden-submit "Next" cannot submit: nothing is accepted and the key is unused;
* R1/A8: a company whose name normalises to nothing (Japanese) still gets exactly one
  submit, recorded by the BF2 backstop with its key consumed;
* BF1: a closed posting is closed by the plain HTTP check, before any model step and
  before the browser.
"""

from __future__ import annotations

import pytest
from testbed.catalog import JOB_FOR, Scenario

from snoozehire.contracts.config import AutonomyConfig
from snoozehire.contracts.jobs import LifecycleState, ParkReason, ScreeningDecision
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.spine.workflow import JobRunStatus
from tests.e2e.conftest import MEMBER, World

pytestmark = [pytest.mark.e2e, pytest.mark.slow]

JAPANESE_COMPANY = "株式会社テスト"
"""A fictional company ("Test Inc." in Japanese): ``normalize_company`` gives ''."""


async def _key(world: World, opportunity_id: str) -> str | None:
    return await world.engine.policy.key_status(
        MEMBER, IdempotencyKey.for_submit(MEMBER, opportunity_id)
    )


async def test_a_dry_run_never_sends_the_hidden_submit_step(world: World) -> None:
    world.configure(dry_run=True)
    opp = await world.eligible(Scenario.HIDDEN_SUBMIT)
    world.script_prepare()

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.READY, result.model_dump_json()
    assert "not sent" in result.detail
    assert world.accepted() == 0
    assert world.attempts() == 0
    assert await _key(world, opp.id) is None
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.PREPARED


async def test_a_run_held_for_approval_never_sends_the_hidden_submit_step(world: World) -> None:
    world.configure(autonomy=AutonomyConfig(submit=False))
    opp = await world.eligible(Scenario.HIDDEN_SUBMIT)
    world.script_prepare()

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.PARKED, result.model_dump_json()
    assert result.park_reason is ParkReason.OTHER
    assert "H6" in result.detail
    assert world.accepted() == 0
    assert world.attempts() == 0
    assert await _key(world, opp.id) is None
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.PREPARED
    assert stored.parked is not None


async def test_a_company_name_that_normalises_to_nothing_still_submits_once(
    world: World,
) -> None:
    posting = world.posting(Scenario.HIDDEN_SUBMIT).model_copy(update={"company": JAPANESE_COMPANY})
    created = await world.engine.store.upsert_posting(MEMBER, posting)
    decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    opp = await world.engine.store.record_screening(MEMBER, created.opportunity.id, decision)
    world.script_prepare()

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.SUBMITTED_UNPLANNED, result.model_dump_json()
    assert await _key(world, opp.id) == "done"
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SUBMITTED_UNPLANNED
    assert world.accepted() == 1

    again = await world.run(opp.id)
    assert again.status is JobRunStatus.SKIPPED
    assert world.attempts() == 1


async def test_a_closed_posting_is_closed_by_bf1_before_tailoring_and_the_browser(
    world: World,
) -> None:
    opp = await world.eligible(Scenario.CLOSED)
    # Nothing is scripted: a model step would fail the run.

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.CLOSED, result.model_dump_json()
    assert "BF1" in result.detail
    assert world.driver.calls == []  # no model token spent
    assert world.testbed.state.applications(JOB_FOR[Scenario.CLOSED]) == []  # no browser
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SCREENED_CLOSED
    assert await world.engine.provenance.get(MEMBER, opp.id) is None

    again = await world.run(opp.id)
    assert again.status is JobRunStatus.SKIPPED


async def test_a_gated_submit_for_a_non_latin_company_goes_through_once(world: World) -> None:
    """The gated ``submit_application`` charges the company cap with the raw name too:
    before round 2, ``authorize`` raised for such a company and it could never submit."""
    posting = world.posting(Scenario.STANDARD).model_copy(update={"company": JAPANESE_COMPANY})
    created = await world.engine.store.upsert_posting(MEMBER, posting)
    decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    opp = await world.engine.store.record_screening(MEMBER, created.opportunity.id, decision)
    world.script_prepare()

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.SUBMITTED, result.model_dump_json()
    assert await _key(world, opp.id) == "done"
    assert world.accepted() == 1
    assert world.attempts() == 1
