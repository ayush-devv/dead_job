"""Shared builders for discovery and screening tests (synthetic data only).

Companies are fictional ("Acme Careers Testbed", "Globex Labs", "Initech Software").
The persona is Asha Test (asha.test@example.com).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Location,
    Opportunity,
    PortalKind,
    SourceKind,
    SourceRef,
    WorkMode,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "discovery"
"""``engine/tests/fixtures/discovery``."""

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
"""A fixed "now" so date rules are deterministic."""

BACKEND_JD = (
    "Acme Careers Testbed is hiring a Backend Engineer II in Pune.\n"
    "Requirements:\n"
    "- 2+ years of experience building services in Python\n"
    "- FastAPI and PostgreSQL in production\n"
    "- REST APIs and SQL\n"
    "Nice to have:\n"
    "- Kafka\n"
    "We offer a hybrid setup and a friendly team. Salary: INR 25-35 LPA."
)


def make_posting(
    title: str = "Backend Engineer II",
    company: str = "Acme Careers Testbed",
    *,
    locations: Sequence[str | Location] = ("Pune, Maharashtra, India",),
    description: str = BACKEND_JD,
    source: SourceKind = SourceKind.TESTBED,
    job_id: str | None = "job-1",
    url: str | None = None,
    work_mode: WorkMode = WorkMode.UNKNOWN,
    requisition_id: str | None = None,
    seen_at: datetime = NOW,
    extras: dict[str, str] | None = None,
    **fields: object,
) -> JobPosting:
    """A valid posting with sensible defaults; ``locations`` may be raw strings."""
    locs = [loc if isinstance(loc, Location) else Location(raw=loc) for loc in locations]
    data: dict[str, object] = {
        "title": title,
        "company": company,
        "locations": locs,
        "work_mode": work_mode,
        "description": description,
        "apply_route": ApplyRoute(
            kind=ApplyRouteKind.EXTERNAL_PORTAL,
            url=url or f"http://127.0.0.1:8000/jobs/{job_id or 'x'}",
            portal=PortalKind.TESTBED,
        ),
        "source_refs": [SourceRef(source=source, source_job_id=job_id, url=url, seen_at=seen_at)],
        "requisition_id": requisition_id,
        "extras": dict(extras or {}),
        **fields,
    }
    return JobPosting.model_validate(data)


def make_opportunity(
    posting: JobPosting,
    *,
    opp_id: str = "opp-1",
    member_id: str = "asha",
    state: LifecycleState = LifecycleState.DISCOVERED,
    applied_at: datetime | None = None,
    last_signal_at: datetime | None = None,
    created_at: datetime = NOW,
) -> Opportunity:
    """An opportunity for ``posting`` in ``state``."""
    return Opportunity(
        id=opp_id,
        member_id=member_id,
        identity=posting.identity(),
        posting=posting,
        state=state,
        applied_at=applied_at,
        last_signal_at=last_signal_at,
        created_at=created_at,
        updated_at=last_signal_at or created_at,
    )
