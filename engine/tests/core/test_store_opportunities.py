"""OpportunityStore behaviour (E1, E2, X8, TM2, R3).

The parity tests run against both the contract fake and the SQL store, so the SQL
implementation keeps exactly the semantics the other modules test against.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC
from pathlib import Path

import pytest

from snoozehire.contracts.errors import InvalidTransition, NotFound
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    OpportunityStore,
    ParkInfo,
    ParkReason,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.store.db import Database
from snoozehire.store.opportunities import SqlOpportunityStore
from tests.contracts.fakes import InMemoryOpportunityStore

S = LifecycleState


@pytest.fixture(params=["memory", "sql"])
async def store(
    request: pytest.FixtureRequest, sqlite_path: Path
) -> AsyncGenerator[OpportunityStore]:
    if request.param == "memory":
        yield InMemoryOpportunityStore()
        return
    database = Database.for_sqlite_file(sqlite_path)
    await database.create_all()
    yield SqlOpportunityStore(database)
    await database.dispose()


def _from_source(
    posting: JobPosting, source: SourceKind, job_id: str, **extra: object
) -> JobPosting:
    return posting.model_copy(
        update={"source_refs": [SourceRef(source=source, source_job_id=job_id)], **extra}
    )


# --------------------------------------------------------------------------- parity


async def test_upsert_creates_then_is_idempotent(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    first = await store.upsert_posting(member_id, sample_posting)
    assert first.created
    assert first.opportunity.state is S.DISCOVERED
    assert first.opportunity.member_id == member_id
    again = await store.upsert_posting(member_id, sample_posting)
    assert not again.created
    assert not again.merged_sources
    assert again.opportunity.id == first.opportunity.id


async def test_same_job_from_another_source_merges(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    first = await store.upsert_posting(member_id, sample_posting)
    other = _from_source(
        sample_posting, SourceKind.ATS_BOARD_API, "gh-777", company="Acme Careers Testbed Pvt. Ltd."
    )
    merged = await store.upsert_posting(member_id, other)
    assert not merged.created
    assert merged.merged_sources
    assert merged.opportunity.id == first.opportunity.id
    assert len(merged.opportunity.posting.source_refs) == 2
    assert merged.opportunity.identity.source_ids == {"testbed:backend-1", "ats_board_api:gh-777"}
    found = await store.find_by_identity(member_id, other.identity())
    assert found is not None
    assert found.id == first.opportunity.id


async def test_different_requisition_is_a_different_job(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    await store.upsert_posting(member_id, sample_posting)
    other = _from_source(sample_posting, SourceKind.JOBSPY, "js-1", requisition_id="TB-0002")
    result = await store.upsert_posting(member_id, other)
    assert result.created
    assert len(await store.list_for_member(member_id)) == 2


async def test_lifecycle_transitions_and_history(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    opp = (await store.upsert_posting(member_id, sample_posting)).opportunity
    await store.transition(member_id, opp.id, S.SCREENED_ELIGIBLE, reason="fit", actor="engine")
    await store.transition(member_id, opp.id, S.PREPARED, reason="tailored", actor="engine")
    event = await store.transition(member_id, opp.id, S.SUBMITTED, reason="ok", actor="browser")
    assert (event.from_state, event.to_state) == (S.PREPARED, S.SUBMITTED)
    with pytest.raises(InvalidTransition):
        await store.transition(member_id, opp.id, S.DISCOVERED, reason="no", actor="engine")
    current = await store.get(member_id, opp.id)
    assert current is not None
    assert current.state is S.SUBMITTED
    assert current.applied_at is not None
    history = await store.history(member_id, opp.id)
    assert [e.to_state for e in history] == [S.SCREENED_ELIGIBLE, S.PREPARED, S.SUBMITTED]
    assert history[-1].actor == "browser"


async def test_park_unpark_and_filters(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    a = (await store.upsert_posting(member_id, sample_posting)).opportunity
    b_posting = _from_source(
        sample_posting, SourceKind.JOBSPY, "js-9", title="Data Engineer", requisition_id="TB-0009"
    )
    b = (await store.upsert_posting(member_id, b_posting)).opportunity
    parked = await store.park(member_id, a.id, ParkInfo(reason=ParkReason.CAPTCHA, detail="x"))
    assert parked.is_parked
    assert [o.id for o in await store.list_for_member(member_id, parked=True)] == [a.id]
    assert [o.id for o in await store.list_for_member(member_id, parked=False)] == [b.id]
    newest_first = await store.list_for_member(member_id)
    assert [o.id for o in newest_first] == [b.id, a.id]
    assert [o.id for o in await store.list_for_member(member_id, limit=1, offset=1)] == [a.id]
    cleared = await store.unpark(member_id, a.id, resolution="solved the captcha")
    assert not cleared.is_parked
    assert cleared.next_action == "solved the captcha"
    await store.transition(member_id, b.id, S.SCREENED_SKIPPED, reason="level", actor="engine")
    skipped = await store.list_for_member(member_id, states=[S.SCREENED_SKIPPED])
    assert [o.id for o in skipped] == [b.id]


async def test_record_screening_moves_state(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    opp = (await store.upsert_posting(member_id, sample_posting)).opportunity
    decision = ScreeningDecision(
        eligible=False,
        outcome=S.SCREENED_SKIPPED,
        park=ParkInfo(reason=ParkReason.LOCATION_UNKNOWN),
    )
    saved = await store.record_screening(member_id, opp.id, decision)
    assert saved.state is S.SCREENED_SKIPPED
    assert saved.screening is not None
    assert saved.screening.outcome is S.SCREENED_SKIPPED
    assert saved.parked is not None
    assert saved.parked.reason is ParkReason.LOCATION_UNKNOWN
    assert [e.reason for e in await store.history(member_id, opp.id)] == ["screening"]


async def test_screening_again_fills_the_postings_blank_fields(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    """A job skipped on its card and screened again once its page was read keeps that
    page's description; what the posting already had is never overwritten (X8)."""
    card = sample_posting.model_copy(update={"description": ""})
    opp = (await store.upsert_posting(member_id, card)).opportunity
    skipped = ScreeningDecision(eligible=False, outcome=S.SCREENED_SKIPPED)
    await store.record_screening(member_id, opp.id, skipped)
    read = card.model_copy(update={"description": "Build APIs in Java.", "title": "Other"})
    eligible = ScreeningDecision(eligible=True, outcome=S.SCREENED_ELIGIBLE)
    saved = await store.record_screening(member_id, opp.id, eligible, filled=read)
    assert saved.state is S.SCREENED_ELIGIBLE
    assert saved.posting.description == "Build APIs in Java."
    assert saved.posting.title == card.title
    stored = await store.get(member_id, opp.id)
    assert stored is not None
    assert stored.posting.description == "Build APIs in Java."


async def test_members_are_isolated(
    store: OpportunityStore, member_id: str, sample_posting: JobPosting
) -> None:
    """TM2: another member's opportunity behaves like a missing one."""
    opp = (await store.upsert_posting(member_id, sample_posting)).opportunity
    assert await store.get("bob", opp.id) is None
    assert await store.find_by_identity("bob", opp.identity) is None
    assert await store.list_for_member("bob") == []
    with pytest.raises(NotFound):
        await store.transition("bob", opp.id, S.SCREENED_ELIGIBLE, reason="x", actor="engine")
    with pytest.raises(NotFound):
        await store.park("bob", opp.id, ParkInfo(reason=ParkReason.OTHER))
    with pytest.raises(NotFound):
        await store.history("bob", opp.id)
    bobs = await store.upsert_posting("bob", sample_posting)
    assert bobs.created
    assert bobs.opportunity.id != opp.id
    still = await store.get(member_id, opp.id)
    assert still is not None
    assert still.state is S.DISCOVERED


# --------------------------------------------------------------------------- SQL only


async def test_sql_round_trip_survives_reopen(
    db: Database, sqlite_path: Path, member_id: str, sample_posting: JobPosting
) -> None:
    store = SqlOpportunityStore(db)
    opp = (await store.upsert_posting(member_id, sample_posting)).opportunity
    await store.annotate(member_id, opp.id, ats_score=91.5, fact_bank_version=2)
    reopened = Database.for_sqlite_file(sqlite_path)
    try:
        loaded = await SqlOpportunityStore(reopened).get(member_id, opp.id)
    finally:
        await reopened.dispose()
    assert loaded is not None
    assert loaded.posting == opp.posting
    assert loaded.identity == opp.identity
    assert loaded.ats_score == 91.5
    assert loaded.fact_bank_version == 2
    assert loaded.created_at.tzinfo is UTC


async def test_annotate_validates_fields(
    db: Database, member_id: str, sample_posting: JobPosting
) -> None:
    store = SqlOpportunityStore(db)
    opp = (await store.upsert_posting(member_id, sample_posting)).opportunity
    with pytest.raises(ValueError, match="cannot annotate"):
        await store.annotate(member_id, opp.id, state="submitted")
    with pytest.raises(ValueError):  # noqa: PT011 - pydantic range error
        await store.annotate(member_id, opp.id, ats_score=150.0)


async def test_list_rejects_bad_paging(db: Database, member_id: str) -> None:
    with pytest.raises(ValueError, match="limit"):
        await SqlOpportunityStore(db).list_for_member(member_id, limit=0)


async def test_source_key_owned_elsewhere_is_not_stolen(
    db: Database, member_id: str, sample_posting: JobPosting
) -> None:
    """X8: one source job ID maps to one opportunity, even when a later posting lists
    the IDs of two different opportunities."""
    store = SqlOpportunityStore(db)
    a = (await store.upsert_posting(member_id, sample_posting)).opportunity
    b_post = _from_source(
        sample_posting, SourceKind.JOBSPY, "js-5", title="Data Engineer", requisition_id=None
    )
    b = (await store.upsert_posting(member_id, b_post)).opportunity
    both = sample_posting.model_copy(
        update={"source_refs": [*sample_posting.source_refs, *b_post.source_refs]}
    )
    result = await store.upsert_posting(member_id, both)
    assert result.opportunity.id == a.id
    assert not result.merged_sources
    b_again = await store.get(member_id, b.id)
    assert b_again is not None
    assert b_again.identity.source_ids == {"jobspy:js-5"}


async def test_concurrent_upserts_from_two_engines_create_one(
    db: Database, db2: Database, member_id: str, sample_posting: JobPosting
) -> None:
    stores = [SqlOpportunityStore(db), SqlOpportunityStore(db2)]
    results = await asyncio.gather(
        *(stores[i % 2].upsert_posting(member_id, sample_posting) for i in range(8))
    )
    assert sum(r.created for r in results) == 1
    assert len({r.opportunity.id for r in results}) == 1
    assert len(await stores[0].list_for_member(member_id)) == 1


async def test_concurrent_transitions_apply_once(
    db: Database, db2: Database, member_id: str, sample_posting: JobPosting
) -> None:
    store_a, store_b = SqlOpportunityStore(db), SqlOpportunityStore(db2)
    opp = (await store_a.upsert_posting(member_id, sample_posting)).opportunity
    await store_a.transition(member_id, opp.id, S.SCREENED_ELIGIBLE, reason="x", actor="engine")
    await store_a.transition(member_id, opp.id, S.PREPARED, reason="x", actor="engine")
    outcomes = await asyncio.gather(
        store_a.transition(member_id, opp.id, S.SUBMITTED, reason="a", actor="engine"),
        store_b.transition(member_id, opp.id, S.SUBMITTED_UNPLANNED, reason="b", actor="engine"),
        return_exceptions=True,
    )
    assert sum(not isinstance(o, BaseException) for o in outcomes) == 1
    assert sum(isinstance(o, InvalidTransition) for o in outcomes) == 1
    history = await store_a.history(member_id, opp.id)
    assert [e.from_state for e in history].count(S.PREPARED) == 1
