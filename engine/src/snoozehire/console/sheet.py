"""The monitoring sheet: one row per opportunity, filters and the funnel (E7, H5, C10).

The console table is the source of truth (ADR-0008); exports and the optional Google
Sheets sync are copies of these rows. Every query is scoped to one member (TM2).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.connectors import SheetRow
from snoozehire.contracts.jobs import (
    LifecycleState,
    Opportunity,
    OpportunityStore,
    ParkReason,
    SourceKind,
)

__all__ = [
    "FUNNEL_LABELS",
    "MAX_ROWS",
    "FunnelStage",
    "SheetFilter",
    "counts_by_state",
    "funnel",
    "matches",
    "member_opportunities",
    "parked_by_reason",
    "resume_version",
    "row_for",
    "sheet_rows",
]

MAX_ROWS = 10_000
"""Upper bound on rows read for one sheet view or export."""

_PAGE = 500

_S = LifecycleState

FUNNEL_LABELS: tuple[str, ...] = (
    "Discovered",
    "Eligible",
    "Prepared",
    "Submitted",
    "Heard back",
    "Assessment",
    "Interview",
    "Offer",
)
"""Funnel stages, each counting opportunities that reached at least that stage."""

_RANK: dict[LifecycleState, int] = {
    _S.DISCOVERED: 0,
    _S.SCREENED_SKIPPED: 0,
    _S.SCREENED_CLOSED: 0,
    _S.SCREENED_ELIGIBLE: 1,
    _S.PREPARED: 2,
    _S.UNKNOWN: 2,
    _S.SUBMITTED: 3,
    _S.SUBMITTED_UNPLANNED: 3,
    _S.ACKNOWLEDGED: 4,
    _S.VIEWED: 4,
    _S.ASSESSMENT: 5,
    _S.INTERVIEW: 6,
    _S.OFFER: 7,
}
_ENDED = frozenset({_S.REJECTED, _S.GHOSTED, _S.WITHDRAWN})


class SheetFilter(BaseModel):
    """Filters of the sheet view and exports. Built leniently from query parameters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: LifecycleState | None = None
    parked: bool | None = None
    source: SourceKind | None = None
    q: str = Field(default="", max_length=200)
    since: date | None = None
    until: date | None = None

    @classmethod
    def from_query(cls, params: Mapping[str, str]) -> SheetFilter:
        """Parse query parameters; unknown or malformed values are ignored."""
        values: dict[str, object] = {}
        state = params.get("state", "")
        if state in LifecycleState.__members__.values():
            values["state"] = LifecycleState(state)
        parked = params.get("parked", "")
        if parked in {"yes", "no"}:
            values["parked"] = parked == "yes"
        source = params.get("source", "")
        if source in SourceKind.__members__.values():
            values["source"] = SourceKind(source)
        values["q"] = params.get("q", "").strip()[:200]
        for name in ("since", "until"):
            raw = params.get(name, "")
            try:
                values[name] = date.fromisoformat(raw) if raw else None
            except ValueError:
                values[name] = None
        return cls.model_validate(values)

    def to_query(self) -> str:
        """The filter as a query string (for export links)."""
        pairs: dict[str, str] = {}
        if self.state is not None:
            pairs["state"] = self.state.value
        if self.parked is not None:
            pairs["parked"] = "yes" if self.parked else "no"
        if self.source is not None:
            pairs["source"] = self.source.value
        if self.q:
            pairs["q"] = self.q
        if self.since is not None:
            pairs["since"] = self.since.isoformat()
        if self.until is not None:
            pairs["until"] = self.until.isoformat()
        return urlencode(pairs)


def resume_version(opportunity: Opportunity) -> str:
    """Which resume went out (C10): the artifact hash, else the fact-bank version."""
    if opportunity.resume_sha256:
        return f"sha256:{opportunity.resume_sha256[:12]}"
    if opportunity.fact_bank_version is not None:
        return f"facts-v{opportunity.fact_bank_version}"
    return ""


def row_for(opportunity: Opportunity) -> SheetRow:
    """Map one opportunity to its sheet row (E7)."""
    posting = opportunity.posting
    first_ref = posting.source_refs[0]
    url = posting.apply_route.url or first_ref.url or ""
    parked = opportunity.parked
    next_action = (parked.action or parked.detail) if parked else (opportunity.next_action or "")
    return SheetRow(
        opportunity_id=opportunity.id,
        status=opportunity.state,
        parked_reason=parked.reason if parked else None,
        company=posting.company,
        role=posting.title,
        location="; ".join(loc.raw for loc in posting.locations),
        source=first_ref.source.value,
        resume_version=resume_version(opportunity),
        ats_score=opportunity.ats_score,
        discovered_at=opportunity.created_at,
        applied_at=opportunity.applied_at,
        last_signal=opportunity.state.value if opportunity.last_signal_at else "",
        last_signal_at=opportunity.last_signal_at,
        next_action=next_action,
        url=url,
    )


def matches(opportunity: Opportunity, flt: SheetFilter) -> bool:
    """True when ``opportunity`` passes every set filter."""
    if flt.state is not None and opportunity.state is not flt.state:
        return False
    if flt.parked is not None and opportunity.is_parked != flt.parked:
        return False
    sources = {ref.source for ref in opportunity.posting.source_refs}
    if flt.source is not None and flt.source not in sources:
        return False
    day = opportunity.created_at.date()
    if flt.since is not None and day < flt.since:
        return False
    if flt.until is not None and day > flt.until:
        return False
    if flt.q:
        needle = flt.q.lower()
        haystack = " ".join(
            [
                opportunity.posting.company,
                opportunity.posting.title,
                *(loc.raw for loc in opportunity.posting.locations),
            ]
        ).lower()
        if needle not in haystack:
            return False
    return True


async def member_opportunities(
    store: OpportunityStore, member_id: MemberId, *, max_rows: int = MAX_ROWS
) -> list[Opportunity]:
    """Every opportunity of ``member_id`` (newest first), paged from the store."""
    rows: list[Opportunity] = []
    offset = 0
    while len(rows) < max_rows:
        limit = min(_PAGE, max_rows - len(rows))
        page = await store.list_for_member(member_id, limit=limit, offset=offset)
        rows.extend(o for o in page if o.member_id == member_id)
        if len(page) < limit:
            break
        offset += limit
    return rows


async def sheet_rows(
    store: OpportunityStore, member_id: MemberId, flt: SheetFilter | None = None
) -> list[SheetRow]:
    """The member's sheet rows after ``flt``."""
    flt = flt or SheetFilter()
    opportunities = await member_opportunities(store, member_id)
    return [row_for(o) for o in opportunities if matches(o, flt)]


class FunnelStage(BaseModel):
    """One funnel bar: how many opportunities reached at least this stage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    count: int = Field(ge=0)
    percent: int = Field(ge=0, le=100)


def _rank(opportunity: Opportunity) -> int:
    if opportunity.state in _ENDED:
        return 3 if opportunity.applied_at is not None else 0
    return _RANK[opportunity.state]


def funnel(opportunities: Sequence[Opportunity]) -> list[FunnelStage]:
    """The funnel (E7). Rejected, ghosted and withdrawn jobs count as submitted when
    they were applied to."""
    ranks = [_rank(o) for o in opportunities]
    total = len(ranks)
    stages: list[FunnelStage] = []
    for index, label in enumerate(FUNNEL_LABELS):
        count = sum(1 for r in ranks if r >= index)
        percent = round(100 * count / total) if total else 0
        stages.append(FunnelStage(label=label, count=count, percent=percent))
    return stages


def counts_by_state(opportunities: Sequence[Opportunity]) -> dict[LifecycleState, int]:
    """How many opportunities are in each lifecycle state (H5)."""
    counter = Counter(o.state for o in opportunities)
    return {state: counter[state] for state in LifecycleState if counter[state]}


def parked_by_reason(opportunities: Sequence[Opportunity]) -> dict[ParkReason, int]:
    """How many parked opportunities wait for each reason (H5)."""
    counter = Counter(o.parked.reason for o in opportunities if o.parked is not None)
    return dict(counter.most_common())
