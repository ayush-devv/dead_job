"""Already applied, re-apply cooldown and per-company cap (A8, A4, ON10).

:class:`ApplicationHistory` is built from the member's opportunities (all sources, not
just LinkedIn, A8). It answers three questions for a new posting:

* **Already applied:** the same job (by :meth:`IdentityKey.matches`) was submitted.
* **Cooldown:** the same company and role were applied to, or rejected, within
  ``caps.reapply_cooldown_days`` (default 90).
* **Per-company cap:** the company already has ``caps.active_applications_per_company``
  (default 2) active or queued applications in the period.

Prior applications imported at setup (ON10) carry their real date in the posting's
``extras["prior_applied_at"]``; it is used instead of the import time.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from snoozehire.contracts.jobs import (
    POST_SUBMIT_STATES,
    IdentityKey,
    JobPosting,
    LifecycleState,
    Opportunity,
    ScreenCode,
    ScreeningReason,
    normalize_title,
)

__all__ = [
    "PRIOR_APPLIED_AT",
    "ApplicationHistory",
    "HistoryEntry",
    "parse_prior_date",
    "role_key",
]

PRIOR_APPLIED_AT = "prior_applied_at"
"""``JobPosting.extras`` key holding the ISO date of an imported prior application (ON10)."""

_S = LifecycleState
_APPLIED: frozenset[LifecycleState] = POST_SUBMIT_STATES | {_S.UNKNOWN}
_ACTIVE_APPLIED: frozenset[LifecycleState] = frozenset(
    {
        _S.SUBMITTED,
        _S.SUBMITTED_UNPLANNED,
        _S.UNKNOWN,
        _S.ACKNOWLEDGED,
        _S.VIEWED,
        _S.ASSESSMENT,
        _S.INTERVIEW,
        _S.OFFER,
    }
)
_QUEUED: frozenset[LifecycleState] = frozenset({_S.SCREENED_ELIGIBLE, _S.PREPARED})
_ROLE_STOPWORDS = frozenset({"and", "of", "the", "for", "with", "in", "at", "to", "a", "an"})


def role_key(title: str) -> frozenset[str]:
    """Order-free key of a role title: "Backend Engineer (Senior)" equals
    "Senior Backend Engineer" (A8 "same company + role")."""
    return frozenset(normalize_title(title).split()) - _ROLE_STOPWORDS


def parse_prior_date(value: str | None) -> datetime | None:
    """Parse an ISO date or datetime from ``extras``; None when absent or invalid."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            day = date.fromisoformat(value)
        except ValueError:
            return None
        return datetime(day.year, day.month, day.day, tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """One opportunity as the history sees it."""

    opportunity_id: str
    identity: IdentityKey
    role: frozenset[str]
    state: LifecycleState
    applied_at: datetime | None = None
    rejected_at: datetime | None = None
    title: str = ""

    @property
    def company(self) -> str:
        """Normalised company (X8)."""
        return self.identity.company

    @classmethod
    def from_opportunity(cls, opp: Opportunity) -> HistoryEntry:
        """Build the entry, preferring an imported prior date (ON10)."""
        prior = parse_prior_date(opp.posting.extras.get(PRIOR_APPLIED_AT))
        candidates = [d for d in (opp.applied_at, prior) if d is not None]
        applied = min(candidates) if candidates else None
        rejected = None
        if opp.state is _S.REJECTED:
            rejected = opp.last_signal_at or opp.updated_at
        return cls(
            opportunity_id=opp.id,
            identity=opp.identity,
            role=role_key(opp.posting.title),
            state=opp.state,
            applied_at=applied,
            rejected_at=rejected,
            title=opp.posting.title,
        )


@dataclass(slots=True)
class ApplicationHistory:
    """The member's applications, for the A8 rules."""

    entries: list[HistoryEntry] = field(default_factory=list[HistoryEntry])

    @classmethod
    def from_opportunities(cls, opportunities: Iterable[Opportunity]) -> ApplicationHistory:
        """Index every opportunity of one member."""
        return cls([HistoryEntry.from_opportunity(o) for o in opportunities])

    def add(self, opportunity: Opportunity) -> None:
        """Add or replace one opportunity, e.g. one screened eligible in this run, so the
        per-company cap also holds within a batch."""
        self.entries = [e for e in self.entries if e.opportunity_id != opportunity.id]
        self.entries.append(HistoryEntry.from_opportunity(opportunity))

    def check(
        self,
        posting: JobPosting,
        *,
        now: datetime,
        cooldown_days: int,
        company_cap: int,
        exclude_id: str | None = None,
    ) -> list[ScreeningReason]:
        """Return the failing A8 reasons for ``posting`` (empty when it may go ahead)."""
        identity = posting.identity()
        others = [e for e in self.entries if e.opportunity_id != exclude_id]
        same_job = next(
            (e for e in others if e.state in _APPLIED and e.identity.matches(identity)), None
        )
        if same_job is not None:
            when = _day(same_job.applied_at)
            return [
                ScreeningReason(
                    code=ScreenCode.ALREADY_APPLIED,
                    detail=f"already applied to this job{when} ({same_job.state.value})",
                )
            ]
        reasons: list[ScreeningReason] = []
        cooldown = self._cooldown(others, identity, role_key(posting.title), now, cooldown_days)
        if cooldown is not None:
            reasons.append(cooldown)
        cap = self._company_cap(others, identity.company, now, cooldown_days, company_cap)
        if cap is not None:
            reasons.append(cap)
        return reasons

    @staticmethod
    def _cooldown(
        entries: list[HistoryEntry],
        identity: IdentityKey,
        role: frozenset[str],
        now: datetime,
        days: int,
    ) -> ScreeningReason | None:
        if days <= 0:
            return None
        window = timedelta(days=days)
        for entry in entries:
            if entry.state not in _APPLIED or entry.company != identity.company:
                continue
            if entry.role != role:
                continue
            marks = [d for d in (entry.applied_at, entry.rejected_at) if d is not None]
            last = max(marks) if marks else None
            if last is None or now - last < window:
                until = f" until {(last + window).date().isoformat()}" if last else ""
                what = "rejected" if entry.rejected_at is not None else "applied"
                return ScreeningReason(
                    code=ScreenCode.COOLDOWN,
                    detail=f"{what} for '{entry.title}' at this company within {days} days"
                    f"{until} (A8)",
                )
        return None

    @staticmethod
    def _company_cap(
        entries: list[HistoryEntry], company: str, now: datetime, days: int, cap: int
    ) -> ScreeningReason | None:
        window = timedelta(days=max(days, 1))
        active = 0
        for entry in entries:
            if entry.company != company:
                continue
            recent = entry.applied_at is None or now - entry.applied_at < window
            if entry.state in _QUEUED or (entry.state in _ACTIVE_APPLIED and recent):
                active += 1
        if active >= cap:
            return ScreeningReason(
                code=ScreenCode.COMPANY_CAP,
                detail=f"{active} active or queued applications at this company; cap is {cap}",
            )
        return None


def _day(moment: datetime | None) -> str:
    return f" on {moment.date().isoformat()}" if moment else ""
