"""Cross-source identity and dedup (X8) and ghost/repost observations (BF20)."""

from __future__ import annotations

from datetime import timedelta

from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    ObservationKind,
    PortalKind,
    Salary,
    SourceKind,
)
from snoozehire.discovery.dedup import ExistingIndex, align_to, dedupe, merge_postings, same_job
from snoozehire.discovery.normalize import LINKEDIN_JOB_ID
from snoozehire.discovery.observations import REPOSTED_EXTRA, observe
from tests.discovery.helpers import NOW, make_opportunity, make_posting

LI_URL = "https://www.linkedin.com/jobs/view/4012345678/"

# --------------------------------------------------------------------------- X8


def test_same_job_across_sources_by_identity() -> None:
    linkedin = make_posting(source=SourceKind.LINKEDIN_SEARCH, job_id="4012345678")
    naukri = make_posting(
        company="Acme Careers Testbed Pvt. Ltd.",
        source=SourceKind.JOBSPY,
        job_id="nk-1",
        title="Backend Engineer 2",
    )
    assert same_job(linkedin, naukri)


def test_same_job_by_platform_key_despite_different_names() -> None:
    card = make_posting(
        company="Acme",
        title="SDE II",
        source=SourceKind.LINKEDIN_SEARCH,
        job_id="4012345678",
        url=LI_URL,
    )
    alert = make_posting(
        company="Acme Careers Testbed",
        title="Backend Engineer II",
        source=SourceKind.JOB_ALERT_EMAIL,
        job_id="4012345678",
        extras={LINKEDIN_JOB_ID: "4012345678"},
    )
    assert same_job(card, alert)


def test_different_requisitions_are_different_jobs() -> None:
    a = make_posting(job_id="a", requisition_id="R-1")
    b = make_posting(job_id="b", requisition_id="R-2")
    assert not same_job(a, b)


def test_dedupe_merges_and_keeps_every_source() -> None:
    linkedin = make_posting(
        source=SourceKind.LINKEDIN_SEARCH, job_id="4012345678", description="", url=LI_URL
    )
    board = make_posting(
        source=SourceKind.ATS_BOARD_API, job_id="gh-1", salary=Salary(min_amount=1, currency="INR")
    )
    other = make_posting(title="Frontend Engineer", job_id="f-1")
    merged = dedupe([linkedin, board, other])
    assert len(merged) == 2
    first = merged[0]
    assert {r.source for r in first.source_refs} == {
        SourceKind.LINKEDIN_SEARCH,
        SourceKind.ATS_BOARD_API,
    }
    assert first.description == board.description  # the longer JD wins
    assert first.salary is not None


def test_merge_fills_apply_route_and_earliest_date() -> None:
    unknown = make_posting(posted_at=NOW, apply_route=ApplyRoute(kind=ApplyRouteKind.UNKNOWN))
    known = make_posting(posted_at=NOW - timedelta(days=3))
    merged = merge_postings(unknown, known)
    assert merged.apply_route.kind is ApplyRouteKind.EXTERNAL_PORTAL
    assert merged.posted_at == NOW - timedelta(days=3)


def test_existing_index_finds_by_platform_key_and_identity() -> None:
    stored = make_opportunity(
        make_posting(
            company="Acme",
            title="SDE II",
            source=SourceKind.LINKEDIN_SEARCH,
            job_id="4012345678",
            url=LI_URL,
        ),
        opp_id="opp-li",
    )
    index = ExistingIndex([stored])
    alert = make_posting(
        company="Acme Careers Testbed",
        title="Software Engineer",
        source=SourceKind.JOB_ALERT_EMAIL,
        job_id="4012345678",
        extras={LINKEDIN_JOB_ID: "4012345678"},
    )
    assert index.find(alert) is stored
    same_identity = make_posting(company="Acme", title="SDE 2", job_id="other")
    assert index.find(same_identity) is stored
    assert index.find(make_posting(title="Designer", job_id="d")) is None
    assert len(index) == 1
    assert index.company("acme") == [stored]


def test_align_to_makes_identity_match() -> None:
    stored = make_opportunity(
        make_posting(
            company="Acme", title="SDE II", job_id="4012345678", url=LI_URL, requisition_id="R-9"
        ),
    )
    alert = make_posting(
        company="Acme Careers Testbed",
        title="Backend Engineer II",
        job_id="x",
        extras={LINKEDIN_JOB_ID: "4012345678"},
    )
    aligned = align_to(alert, stored)
    assert stored.identity.matches(aligned.identity())
    assert aligned.source_refs == alert.source_refs
    untouched = make_posting(company="Acme", title="SDE II", requisition_id="R-9")
    assert align_to(untouched, stored) is untouched


# --------------------------------------------------------------------------- BF20


def _kinds(posting_obs: list[ObservationKind]) -> set[ObservationKind]:
    return set(posting_obs)


def test_fresh_posting_has_no_observations() -> None:
    assert observe(make_posting(posted_at=NOW - timedelta(days=2)), now=NOW) == []


def test_stale_and_ghost() -> None:
    stale = make_posting(posted_at=NOW - timedelta(days=45))
    assert _kinds([o.kind for o in observe(stale, now=NOW)]) == {ObservationKind.STALE_POSTING}
    ghost = make_posting(posted_at=NOW - timedelta(days=90))
    kinds = _kinds([o.kind for o in observe(ghost, now=NOW)])
    assert kinds == {ObservationKind.STALE_POSTING, ObservationKind.GHOST_SUSPECTED}


def test_evergreen_wording_is_a_ghost_sign() -> None:
    posting = make_posting(description="Join our talent pool for future opportunities.")
    (obs,) = observe(posting, now=NOW)
    assert obs.kind is ObservationKind.GHOST_SUSPECTED
    assert "talent pool" in obs.detail


def test_repost_and_duplicate_listing() -> None:
    first = make_posting(
        source=SourceKind.LINKEDIN_SEARCH, job_id="111", seen_at=NOW - timedelta(days=20)
    )
    again = make_posting(source=SourceKind.LINKEDIN_SEARCH, job_id="222", seen_at=NOW)
    reposted = merge_postings(first, again)
    assert ObservationKind.REPOST in {o.kind for o in observe(reposted, now=NOW)}
    twin = make_posting(source=SourceKind.LINKEDIN_SEARCH, job_id="333", seen_at=NOW)
    duplicate = merge_postings(again, twin)
    assert ObservationKind.DUPLICATE_REQUISITION in {o.kind for o in observe(duplicate, now=NOW)}
    flagged = make_posting(extras={REPOSTED_EXTRA: "true"})
    assert [o.kind for o in observe(flagged, now=NOW)] == [ObservationKind.REPOST]


def test_aggregator_signals() -> None:
    agency = make_posting(company="Bright Staffing Solutions")
    client = make_posting(description="We are hiring on behalf of our client, a fintech.")
    aggregator = make_posting(
        apply_route=ApplyRoute(
            kind=ApplyRouteKind.EXTERNAL_PORTAL,
            url="https://www.jooble.org/desc/1",
            portal=PortalKind.UNKNOWN,
        )
    )
    for posting in (agency, client, aggregator):
        assert ObservationKind.AGGREGATOR in {o.kind for o in observe(posting, now=NOW)}
