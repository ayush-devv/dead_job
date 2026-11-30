"""A LinkedIn job whose Apply goes off-site is applied on the careers portal (B1, A3).

The scheduled discovery tick reads the testbed's LinkedIn-like search in the member's
own browser and opens the job page (A3). The job page's off-site "Apply" link turns
the job into an ``external_portal`` route to the Acme Careers posting page. The job
workflow then tailors (scripted model), and the ``testbed`` tier-1 careers adapter
opens the application from that posting page, enters the emailed code and submits
exactly once (R1). LinkedIn Easy Apply never runs, and nothing is parked as
``unknown_portal``.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from testbed.linkedin import LINKEDIN_JOBS

from snoozehire.app import EngineRuntime
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.config import SearchConfig
from snoozehire.contracts.jobs import ApplyRouteKind, LifecycleState, SourceKind
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.spine.runtime import ScheduledModule
from snoozehire.spine.workflow import JobRunStatus
from tests.e2e.conftest import MEMBER, TESTBED_HOST, World

pytestmark = [pytest.mark.e2e, pytest.mark.slow]

LINKEDIN_JOB_ID = "4100000001"


async def _members() -> list[MemberId]:
    return [MEMBER]


async def test_linkedin_offsite_job_is_applied_through_the_careers_adapter(
    world: World,
) -> None:
    [listing] = [j for j in LINKEDIN_JOBS if j.job_id == LINKEDIN_JOB_ID]
    assert listing.apply_kind is ApplyRouteKind.EXTERNAL_PORTAL
    careers_job = listing.careers_job_id
    assert careers_job is not None
    world.configure(
        searches=[
            SearchConfig(
                name="linkedin backend",
                source=SourceKind.LINKEDIN_SEARCH,
                keywords=["Backend"],
                locations=["Pune"],
                pages=1,
            )
        ]
    )

    # Discovery: search page, then the job page (A1, A3), then screening (A4).
    runtime = EngineRuntime(world.engine, members=_members)
    tick = await runtime.spine.ticker.tick(MEMBER, ScheduledModule.DISCOVERY, utc_now())
    assert tick.status == "ran", tick.detail
    found = [
        o
        for o in await world.engine.store.list_for_member(MEMBER)
        if any(
            r.source is SourceKind.LINKEDIN_SEARCH and r.source_job_id == LINKEDIN_JOB_ID
            for r in o.posting.source_refs
        )
    ]
    assert len(found) == 1, [o.posting.title for o in found]
    [opp] = found
    hits = world.testbed.state.linkedin_hits()
    assert hits.get(f"/linkedin/jobs/view/{LINKEDIN_JOB_ID}/") == 1

    # B1: the off-site Apply made it a careers-portal job, not a LinkedIn one.
    route = opp.posting.apply_route
    assert route.kind is ApplyRouteKind.EXTERNAL_PORTAL, route
    assert route.url == world.testbed.job_url(careers_job)
    assert urlsplit(route.url).hostname == TESTBED_HOST
    assert opp.state is LifecycleState.SCREENED_ELIGIBLE, opp.screening

    # Tailor + ATS loop (scripted model), then the testbed careers adapter applies.
    world.script_prepare()
    result = await world.run(opp.id)
    assert result.status is JobRunStatus.SUBMITTED, result.model_dump_json()

    # Exactly one application reached the portal, for the posting LinkedIn linked to.
    assert world.attempts() == 1
    [submission] = world.testbed.state.accepted_submissions()
    assert submission.job_id == careers_job
    assert submission.email == "asha.test@example.com"
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SUBMITTED
    assert stored.parked is None
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) == "done"
    assert world.evidence_files(opp.id), "no evidence was saved"
    # The tier-1 adapter did the work: no tier-2 (model-driven) apply step was asked for.
    world.driver.assert_exhausted()
