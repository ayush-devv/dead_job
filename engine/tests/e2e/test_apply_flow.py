"""The full apply flow, end to end (BUILD_BRIEF section 5, R1, BF2, BF3, BF4, C5-C10, E2):

discovered job -> screening -> tailor + ATS loop (scripted model) -> apply through the
``testbed`` tier-1 adapter -> OTP from the fake mailbox -> exactly one submit ->
confirmation detected -> evidence saved -> lifecycle ``submitted``.
"""

from __future__ import annotations

import pytest
from testbed.catalog import Scenario
from testbed.signals import EXPECTED

from snoozehire.contracts.errors import IdempotencyConflict
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    SideEffectKind,
    SideEffectRequest,
)
from snoozehire.spine.workflow import JobRunStatus
from tests.e2e.conftest import MEMBER, World

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


async def test_discovered_job_is_screened_tailored_and_submitted_exactly_once(
    world: World,
) -> None:
    # Discovery and screening (A1, A4, X8).
    report = await world.discover(Scenario.STANDARD)
    assert report.found == 1
    opp = await world.opportunity(Scenario.STANDARD)
    assert opp.state is LifecycleState.SCREENED_ELIGIBLE, opp.screening

    # Tailor + ATS loop + apply (scripted model, real scorer, renderer and gate).
    world.script_prepare()
    result = await world.run(opp.id)
    expected = EXPECTED[Scenario.STANDARD]
    assert result.status is JobRunStatus.SUBMITTED, result.model_dump_json()
    assert result.ats_score is not None
    assert result.ats_score >= 90.0
    assert result.iterations == 1

    # Exactly one application reached the portal, and it was confirmed (R1, BF2).
    assert world.accepted() == expected.accepted_submissions == 1
    assert world.attempts() == 1
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is expected.lifecycle is LifecycleState.SUBMITTED
    assert stored.applied_at is not None
    assert stored.resume_sha256 is not None  # C10: the uploaded resume is the chosen one
    assert stored.parked is None
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) == "done"

    # The OTP came from the fake mailbox; the engine typed it (B4, BF4).
    sent = world.testbed.state.sent_emails()
    assert len(sent) == 1
    assert sent[0].delivered
    code = sent[0].code
    assert code
    events = await world.engine.store.history(MEMBER, opp.id)
    assert all(code not in event.reason for event in events)

    # Evidence and provenance were saved (BF3, C10).
    files = world.evidence_files(opp.id)
    assert files, "no evidence was saved"
    assert any(p.suffix == ".png" for p in files)
    provenance = await world.engine.provenance.get(MEMBER, opp.id)
    assert provenance is not None
    assert provenance.artifact.sha256 == stored.resume_sha256

    # A second run, or any other submit of the same job, is refused (R1).
    again = await world.run(opp.id)
    assert again.status is JobRunStatus.SKIPPED
    with pytest.raises(IdempotencyConflict):
        await world.engine.policy.authorize(
            SideEffectRequest(
                kind=SideEffectKind.SUBMIT_APPLICATION,
                member_id=MEMBER,
                module=ModuleName.APPLY,
                opportunity_id=opp.id,
                idempotency_key=key,
                charges=[BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY)],
            )
        )
    assert world.accepted() == 1
    world.driver.assert_exhausted()
