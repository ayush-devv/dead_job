"""Shared helpers for mail tests: synthetic postings and submitted opportunities."""

from __future__ import annotations

from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Opportunity,
    PortalKind,
    SourceKind,
    SourceRef,
)
from tests.contracts.fakes import InMemoryOpportunityStore

_PATH = (
    LifecycleState.SCREENED_ELIGIBLE,
    LifecycleState.PREPARED,
    LifecycleState.SUBMITTED,
)


def posting(
    company: str,
    title: str = "Backend Engineer",
    *,
    url: str = "https://boards.greenhouse.io/example/jobs/1",
    portal: PortalKind = PortalKind.GREENHOUSE,
    job_id: str | None = None,
    requisition: str | None = None,
) -> JobPosting:
    """A synthetic posting at a fictional company."""
    return JobPosting(
        title=title,
        company=company,
        apply_route=ApplyRoute(kind=ApplyRouteKind.EXTERNAL_PORTAL, url=url, portal=portal),
        source_refs=[
            SourceRef(source=SourceKind.TESTBED, source_job_id=job_id or f"{company}-{title}")
        ],
        requisition_id=requisition,
    )


async def submitted(
    store: InMemoryOpportunityStore,
    member_id: str,
    job: JobPosting,
    *,
    until: LifecycleState = LifecycleState.SUBMITTED,
) -> Opportunity:
    """Create the opportunity and walk it to ``until`` (default ``submitted``)."""
    result = await store.upsert_posting(member_id, job)
    for state in _PATH:
        await store.transition(
            member_id, result.opportunity.id, state, reason="test", actor="engine"
        )
        if state is until:
            break
    opp = await store.get(member_id, result.opportunity.id)
    assert opp is not None
    return opp
