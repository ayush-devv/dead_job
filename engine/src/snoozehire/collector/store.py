"""The post log: every post seen, with its decision and reason (D4).

:class:`PostStore` is the protocol; core's ``snoozehire.store`` provides the durable
table (member-scoped, unique on ``(member_id, post_id)``). :class:`InMemoryPostStore`
is the single-process implementation for tests and dry runs.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import AwareDatetime, Field

from snoozehire.contracts._base import ContractModel, utc_now

from .classifier import PostAssessment
from .posts import LinkedInPost
from .rules import ScamFlag

__all__ = ["InMemoryPostStore", "PostDecision", "PostRecord", "PostRoute", "PostStore"]


class PostRoute(StrEnum):
    """Where a post was routed (D3)."""

    APPLY = "apply"
    """A job link: becomes an opportunity for the apply pipeline (A or B)."""
    OUTREACH = "outreach"
    """"Email me": becomes an email opportunity for outreach (O)."""
    PARK_DM = "park_dm"
    """"DM me" or "comment": parked for the member to respond themselves (D3 ``[A]``)."""
    REVIEW = "review"
    """Hiring and relevant, but the route is unclear: parked as low confidence."""
    SKIP_NOT_HIRING = "skip_not_hiring"
    SKIP_NOT_FIT = "skip_not_fit"
    SKIP_SCAM = "skip_scam"
    SKIP_NO_ROUTE = "skip_no_route"
    SKIP_INCOMPLETE = "skip_incomplete"
    UNCLASSIFIED = "unclassified"
    """The model step failed; the post is retried on the next scan."""


FINAL_ROUTES = frozenset(set(PostRoute) - {PostRoute.UNCLASSIFIED})


class PostDecision(ContractModel):
    """The routing decision for one post, with its reasons (D3, D4, PR-6)."""

    post_id: str
    route: PostRoute
    reasons: list[str] = Field(default_factory=list[str])
    scam_flags: list[ScamFlag] = Field(default_factory=list[ScamFlag])
    opportunity_id: str | None = None
    created_opportunity: bool = False
    decided_at: AwareDatetime = Field(default_factory=utc_now)

    @property
    def final(self) -> bool:
        """True when the post need not be classified again."""
        return self.route in FINAL_ROUTES


class PostRecord(ContractModel):
    """One logged post (D4)."""

    member_id: str
    post: LinkedInPost
    assessment: PostAssessment
    decision: PostDecision
    first_seen_at: AwareDatetime = Field(default_factory=utc_now)
    last_seen_at: AwareDatetime = Field(default_factory=utc_now)
    times_seen: int = Field(default=1, ge=1)


@runtime_checkable
class PostStore(Protocol):
    """Member-scoped post log (D4, TM2)."""

    async def get(self, member_id: str, post_id: str) -> PostRecord | None:
        """Return the logged post, or None."""
        ...

    async def save(self, record: PostRecord) -> PostRecord:
        """Insert or replace the record for ``(member_id, post_id)``."""
        ...

    async def find_by_opportunity(self, member_id: str, opportunity_id: str) -> PostRecord | None:
        """Return the post that created or fed an opportunity (outreach needs its author)."""
        ...

    async def list_for_member(self, member_id: str, *, limit: int = 500) -> list[PostRecord]:
        """The member's posts, newest first."""
        ...


class InMemoryPostStore:
    """A :class:`PostStore` in a dict (single process, not durable)."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], PostRecord] = {}

    async def get(self, member_id: str, post_id: str) -> PostRecord | None:
        return self._rows.get((member_id, post_id))

    async def save(self, record: PostRecord) -> PostRecord:
        self._rows[(record.member_id, record.post.post_id)] = record
        return record

    async def find_by_opportunity(self, member_id: str, opportunity_id: str) -> PostRecord | None:
        return next(
            (
                r
                for (owner, _), r in self._rows.items()
                if owner == member_id and r.decision.opportunity_id == opportunity_id
            ),
            None,
        )

    async def list_for_member(self, member_id: str, *, limit: int = 500) -> list[PostRecord]:
        rows = [r for (owner, _), r in self._rows.items() if owner == member_id]
        rows.sort(key=lambda r: r.last_seen_at, reverse=True)
        return rows[:limit]
