"""SQL implementation of :class:`~snoozehire.contracts.jobs.OpportunityStore`
(E1, E2, X8, TM2, R3).

Every query filters on the calling member's ID. Another member's opportunity behaves
exactly like a missing one (``None`` or :class:`NotFound`), so IDs never leak (TM2).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.errors import InvalidTransition, NotFound
from snoozehire.contracts.jobs import (
    SUBMITTED_STATES,
    ApplyRoute,
    ApplyRouteKind,
    IdentityKey,
    JobPosting,
    LifecycleEvent,
    LifecycleState,
    Opportunity,
    ParkInfo,
    ScreeningDecision,
    SourceRef,
    UpsertResult,
    can_transition,
)

from .db import Database, lock_member, rowcount
from .models import LifecycleEventRow, OpportunityRow, OpportunitySourceRow

__all__ = ["MAX_PAGE_SIZE", "SqlOpportunityStore", "new_id"]

MAX_PAGE_SIZE = 1000
"""Upper bound of ``limit`` in :meth:`SqlOpportunityStore.list_for_member`."""

_ANNOTATABLE = frozenset(
    {"ats_score", "resume_sha256", "fact_bank_version", "last_signal_at", "next_action"}
)
_FILL_BLANKS = ("description", "company_about", "salary", "posted_at", "requisition_id")


def new_id(prefix: str) -> str:
    """Return a new random identifier such as ``opp-3f2a...`` (safe ``Identifier``)."""
    return f"{prefix}-{uuid.uuid4().hex}"


def _ref_key(ref: SourceRef) -> tuple[str, str | None, str | None]:
    return (ref.source.value, ref.source_job_id, ref.url)


def _to_opportunity(row: OpportunityRow) -> Opportunity:
    return Opportunity(
        id=row.id,
        member_id=row.member_id,
        identity=IdentityKey.model_validate(row.identity),
        posting=JobPosting.model_validate(row.posting),
        state=LifecycleState(row.state),
        parked=None if row.parked is None else ParkInfo.model_validate(row.parked),
        screening=None
        if row.screening is None
        else ScreeningDecision.model_validate(row.screening),
        ats_score=row.ats_score,
        resume_sha256=row.resume_sha256,
        fact_bank_version=row.fact_bank_version,
        applied_at=row.applied_at,
        last_signal_at=row.last_signal_at,
        next_action=row.next_action,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_event(row: LifecycleEventRow) -> LifecycleEvent:
    return LifecycleEvent(
        member_id=row.member_id,
        opportunity_id=row.opportunity_id,
        from_state=LifecycleState(row.from_state),
        to_state=LifecycleState(row.to_state),
        reason=row.reason,
        actor=row.actor,
        at=row.at,
    )


def _set_identity(row: OpportunityRow, identity: IdentityKey) -> None:
    row.identity = identity.model_dump(mode="json")
    row.identity_company = identity.company
    row.identity_title = identity.title
    row.identity_requisition = identity.requisition_id
    row.identity_version = identity.version


def _set_parked(row: OpportunityRow, info: ParkInfo | None) -> None:
    row.parked = None if info is None else info.model_dump(mode="json")
    row.park_reason = None if info is None else info.reason.value


def _merge_posting(existing: JobPosting, incoming: JobPosting, refs: list[SourceRef]) -> JobPosting:
    """Keep the existing posting, add new source refs and fill blank fields (X8)."""
    update_fields: dict[str, object] = {"source_refs": [*existing.source_refs, *refs]}
    for name in _FILL_BLANKS:
        if not getattr(existing, name) and getattr(incoming, name):
            update_fields[name] = getattr(incoming, name)
    if not existing.locations and incoming.locations:
        update_fields["locations"] = incoming.locations
    if existing.apply_route.kind is ApplyRouteKind.UNKNOWN:
        update_fields["apply_route"] = incoming.apply_route
    return existing.model_copy(update=update_fields)


class SqlOpportunityStore:
    """Member-scoped opportunity persistence on SQLAlchemy (E1, X8, TM2)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------ reads

    async def _row(
        self, session: AsyncSession, member_id: str, opportunity_id: str
    ) -> OpportunityRow | None:
        stmt = select(OpportunityRow).where(
            OpportunityRow.member_id == member_id, OpportunityRow.id == opportunity_id
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def _require(
        self, session: AsyncSession, member_id: str, opportunity_id: str
    ) -> OpportunityRow:
        row = await self._row(session, member_id, opportunity_id)
        if row is None:
            msg = f"no opportunity {opportunity_id!r} for member {member_id!r}"
            raise NotFound(msg)
        return row

    async def get(self, member_id: str, opportunity_id: str) -> Opportunity | None:
        """Return one opportunity of ``member_id``, or None."""
        async with self._db.session() as session:
            row = await self._row(session, member_id, opportunity_id)
            return None if row is None else _to_opportunity(row)

    async def _match(
        self, session: AsyncSession, member_id: str, identity: IdentityKey
    ) -> OpportunityRow | None:
        if identity.source_ids:
            stmt = (
                select(OpportunityRow)
                .join(
                    OpportunitySourceRow, OpportunitySourceRow.opportunity_id == OpportunityRow.id
                )
                .where(
                    OpportunityRow.member_id == member_id,
                    OpportunitySourceRow.member_id == member_id,
                    OpportunitySourceRow.source_key.in_(sorted(identity.source_ids)),
                )
                .order_by(OpportunityRow.created_at)
                .limit(1)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is not None:
                return row
        stmt = (
            select(OpportunityRow)
            .where(
                OpportunityRow.member_id == member_id,
                OpportunityRow.identity_company == identity.company,
            )
            .order_by(OpportunityRow.created_at)
        )
        for row in (await session.execute(stmt)).scalars():
            if IdentityKey.model_validate(row.identity).matches(identity):
                return row
        return None

    async def find_by_identity(self, member_id: str, identity: IdentityKey) -> Opportunity | None:
        """Return the opportunity whose identity matches ``identity`` (X8)."""
        async with self._db.session() as session:
            row = await self._match(session, member_id, identity)
            return None if row is None else _to_opportunity(row)

    async def list_for_member(
        self,
        member_id: str,
        *,
        states: Collection[LifecycleState] | None = None,
        parked: bool | None = None,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[Opportunity]:
        """List the member's opportunities, newest first (or ``oldest_first``),
        optionally filtered."""
        if not 1 <= limit <= MAX_PAGE_SIZE or offset < 0:
            msg = f"limit must be 1..{MAX_PAGE_SIZE} and offset >= 0"
            raise ValueError(msg)
        stmt = select(OpportunityRow).where(OpportunityRow.member_id == member_id)
        if states is not None:
            stmt = stmt.where(OpportunityRow.state.in_([s.value for s in states]))
        if parked is True:
            stmt = stmt.where(OpportunityRow.park_reason.is_not(None))
        elif parked is False:
            stmt = stmt.where(OpportunityRow.park_reason.is_(None))
        if oldest_first:
            stmt = stmt.order_by(OpportunityRow.created_at.asc(), OpportunityRow.id.asc())
        else:
            stmt = stmt.order_by(OpportunityRow.created_at.desc(), OpportunityRow.id.desc())
        async with self._db.session() as session:
            rows = (await session.execute(stmt.limit(limit).offset(offset))).scalars().all()
            return [_to_opportunity(r) for r in rows]

    async def history(self, member_id: str, opportunity_id: str) -> list[LifecycleEvent]:
        """Return the opportunity's lifecycle events, oldest first (PR-6)."""
        async with self._db.session() as session:
            await self._require(session, member_id, opportunity_id)
            stmt = (
                select(LifecycleEventRow)
                .where(
                    LifecycleEventRow.member_id == member_id,
                    LifecycleEventRow.opportunity_id == opportunity_id,
                )
                .order_by(LifecycleEventRow.id)
            )
            return [_to_event(r) for r in (await session.execute(stmt)).scalars()]

    # ------------------------------------------------------------------ upsert (X8)

    async def upsert_posting(self, member_id: str, posting: JobPosting) -> UpsertResult:
        """Create an opportunity for ``posting`` or merge it into the matching one (X8)."""
        try:
            return await self._upsert_once(member_id, posting)
        except IntegrityError:
            # A concurrent writer created the same source key first: merge into it.
            return await self._upsert_once(member_id, posting)

    async def _upsert_once(self, member_id: str, posting: JobPosting) -> UpsertResult:
        identity = posting.identity()
        async with self._db.transaction() as session:
            await lock_member(session, member_id)
            row = await self._match(session, member_id, identity)
            if row is None:
                return await self._create(session, member_id, posting, identity)
            return await self._merge(session, row, posting, identity)

    async def _taken_keys(
        self, session: AsyncSession, member_id: str, keys: Sequence[str]
    ) -> set[str]:
        if not keys:
            return set()
        stmt = select(OpportunitySourceRow.source_key).where(
            OpportunitySourceRow.member_id == member_id,
            OpportunitySourceRow.source_key.in_(list(keys)),
        )
        return {k for k in (await session.execute(stmt)).scalars() if k is not None}

    def _add_sources(
        self, session: AsyncSession, member_id: str, opportunity_id: str, refs: Sequence[SourceRef]
    ) -> None:
        seen: set[str] = set()
        for ref in refs:
            key = ref.source_key
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            session.add(
                OpportunitySourceRow(
                    member_id=member_id,
                    opportunity_id=opportunity_id,
                    source=ref.source.value,
                    source_job_id=ref.source_job_id,
                    source_key=ref.source_key,
                    url=ref.url,
                    seen_at=ref.seen_at,
                )
            )

    async def _create(
        self, session: AsyncSession, member_id: str, posting: JobPosting, identity: IdentityKey
    ) -> UpsertResult:
        now = utc_now()
        row = OpportunityRow(
            id=new_id("opp"),
            member_id=member_id,
            state=LifecycleState.DISCOVERED.value,
            posting=posting.model_dump(mode="json"),
            created_at=now,
            updated_at=now,
        )
        _set_identity(row, identity)
        _set_parked(row, None)
        session.add(row)
        await session.flush()
        self._add_sources(session, member_id, row.id, posting.source_refs)
        await session.flush()
        return UpsertResult(opportunity=_to_opportunity(row), created=True)

    async def _merge(
        self, session: AsyncSession, row: OpportunityRow, posting: JobPosting, identity: IdentityKey
    ) -> UpsertResult:
        existing = JobPosting.model_validate(row.posting)
        known = {_ref_key(r) for r in existing.source_refs}
        fresh = [r for r in posting.source_refs if _ref_key(r) not in known]
        keys = [r.source_key for r in fresh if r.source_key is not None]
        own = {
            k
            for k in (
                await session.execute(
                    select(OpportunitySourceRow.source_key).where(
                        OpportunitySourceRow.member_id == row.member_id,
                        OpportunitySourceRow.opportunity_id == row.id,
                    )
                )
            ).scalars()
            if k is not None
        }
        taken = (await self._taken_keys(session, row.member_id, keys)) - own
        # A source ID already owned by another opportunity stays with it (unique key).
        fresh = [r for r in fresh if r.source_key is None or r.source_key not in taken]
        if not fresh:
            return UpsertResult(opportunity=_to_opportunity(row), created=False)
        current = IdentityKey.model_validate(row.identity)
        added_ids = {r.source_key for r in fresh if r.source_key is not None}
        merged_identity = current.model_copy(
            update={
                "source_ids": current.source_ids | added_ids,
                "requisition_id": current.requisition_id or identity.requisition_id,
            }
        )
        row.posting = _merge_posting(existing, posting, fresh).model_dump(mode="json")
        _set_identity(row, merged_identity)
        row.updated_at = utc_now()
        new_rows = [r for r in fresh if r.source_key is None or r.source_key not in own]
        self._add_sources(session, row.member_id, row.id, new_rows)
        await session.flush()
        return UpsertResult(opportunity=_to_opportunity(row), created=False, merged_sources=True)

    # ------------------------------------------------------------------ writes

    async def transition(
        self,
        member_id: str,
        opportunity_id: str,
        to_state: LifecycleState,
        *,
        reason: str,
        actor: str,
        at: datetime | None = None,
    ) -> LifecycleEvent:
        """Move to ``to_state`` if allowed, else raise :class:`InvalidTransition` (E2, R3).

        The update is conditional on the state read, so two concurrent transitions can
        never both apply from the same starting state. ``at`` back-dates the event and
        ``applied_at`` (imported history, ON10).
        """
        async with self._db.transaction() as session:
            return await self._transition(
                session, member_id, opportunity_id, to_state, reason, actor, at=at
            )

    async def _transition(
        self,
        session: AsyncSession,
        member_id: str,
        opportunity_id: str,
        to_state: LifecycleState,
        reason: str,
        actor: str,
        *,
        at: datetime | None = None,
    ) -> LifecycleEvent:
        row = await self._require(session, member_id, opportunity_id)
        current = LifecycleState(row.state)
        if not can_transition(current, to_state):
            raise InvalidTransition(current, to_state)
        now = utc_now()
        happened = at or now
        values: dict[str, Any] = {"state": to_state.value, "updated_at": now}
        if to_state in SUBMITTED_STATES and row.applied_at is None:
            values["applied_at"] = happened
        stmt = (
            update(OpportunityRow)
            .where(
                OpportunityRow.member_id == member_id,
                OpportunityRow.id == opportunity_id,
                OpportunityRow.state == current.value,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if rowcount(await session.execute(stmt)) != 1:
            await session.refresh(row)
            raise InvalidTransition(LifecycleState(row.state), to_state)
        event = LifecycleEventRow(
            member_id=member_id,
            opportunity_id=opportunity_id,
            from_state=current.value,
            to_state=to_state.value,
            reason=reason,
            actor=actor,
            at=happened,
        )
        session.add(event)
        await session.flush()
        await session.refresh(row)
        return _to_event(event)

    async def park(self, member_id: str, opportunity_id: str, info: ParkInfo) -> Opportunity:
        """Mark the opportunity parked with ``info`` (E2, B6)."""
        async with self._db.transaction() as session:
            row = await self._require(session, member_id, opportunity_id)
            _set_parked(row, info)
            row.updated_at = utc_now()
            await session.flush()
            return _to_opportunity(row)

    async def unpark(self, member_id: str, opportunity_id: str, *, resolution: str) -> Opportunity:
        """Clear the parked flag after the member resolved it (H9)."""
        async with self._db.transaction() as session:
            row = await self._require(session, member_id, opportunity_id)
            _set_parked(row, None)
            row.next_action = resolution
            row.updated_at = utc_now()
            await session.flush()
            return _to_opportunity(row)

    async def record_screening(
        self,
        member_id: str,
        opportunity_id: str,
        decision: ScreeningDecision,
        *,
        filled: JobPosting | None = None,
    ) -> Opportunity:
        """Store the screening decision and move to its outcome state (A4); ``filled``
        fills the stored posting's blank fields (a job screened again, its page read)."""
        async with self._db.transaction() as session:
            row = await self._require(session, member_id, opportunity_id)
            if LifecycleState(row.state) is not decision.outcome:
                await self._transition(
                    session, member_id, opportunity_id, decision.outcome, "screening", "engine"
                )
            if filled is not None:
                existing = JobPosting.model_validate(row.posting)
                row.posting = _merge_posting(existing, filled, []).model_dump(mode="json")
            row.screening = decision.model_dump(mode="json")
            if decision.park is not None:
                _set_parked(row, decision.park)
            row.updated_at = utc_now()
            await session.flush()
            return _to_opportunity(row)

    async def record_preparation(
        self,
        member_id: str,
        opportunity_id: str,
        *,
        ats_score: float,
        resume_sha256: str,
        fact_bank_version: int,
    ) -> Opportunity:
        """Link the chosen tailored resume to the opportunity (C10, ADR-0005 ATS gate)."""
        return await self.annotate(
            member_id,
            opportunity_id,
            ats_score=ats_score,
            resume_sha256=resume_sha256,
            fact_bank_version=fact_bank_version,
        )

    async def set_apply_route(
        self, member_id: str, opportunity_id: str, route: ApplyRoute
    ) -> Opportunity:
        """Replace the posting's apply route (B1: the job moved to the company's site)."""
        async with self._db.transaction() as session:
            row = await self._require(session, member_id, opportunity_id)
            posting = JobPosting.model_validate(row.posting)
            row.posting = posting.model_copy(update={"apply_route": route}).model_dump(mode="json")
            row.updated_at = utc_now()
            await session.flush()
            return _to_opportunity(row)

    async def record_signal(
        self,
        member_id: str,
        opportunity_id: str,
        *,
        at: datetime,
        next_action: str | None = None,
    ) -> Opportunity:
        """Set ``last_signal_at`` (and ``next_action``) from an inbox signal (E7, BF23)."""
        fields: dict[str, float | int | str | datetime | None] = {"last_signal_at": at}
        if next_action is not None:
            fields["next_action"] = next_action
        return await self.annotate(member_id, opportunity_id, **fields)

    async def annotate(
        self, member_id: str, opportunity_id: str, **fields: float | int | str | datetime | None
    ) -> Opportunity:
        """Set provenance and follow-up fields: ``ats_score``, ``resume_sha256``,
        ``fact_bank_version``, ``last_signal_at``, ``next_action`` (C10, E7)."""
        unknown = set(fields) - _ANNOTATABLE
        if unknown:
            msg = f"cannot annotate {sorted(unknown)}; allowed: {sorted(_ANNOTATABLE)}"
            raise ValueError(msg)
        async with self._db.transaction() as session:
            row = await self._require(session, member_id, opportunity_id)
            candidate = _to_opportunity(row).model_copy(update=fields)
            validated = Opportunity.model_validate(candidate.model_dump())
            for name in fields:
                setattr(row, name, getattr(validated, name))
            row.updated_at = utc_now()
            await session.flush()
            return _to_opportunity(row)
