"""Cross-source identity and dedup (X8, R1).

Two postings are the same job when their :class:`IdentityKey` values match (company +
normalised title + requisition or source IDs) **or** when they share a platform key
(the same LinkedIn, Greenhouse or Lever job ID reached through different channels, for
example a LinkedIn search card and a LinkedIn job-alert email).

* :func:`dedupe` merges one batch, keeping every source sighting (D4, E1).
* :class:`ExistingIndex` finds the stored opportunity a new posting belongs to, so the
  store merges it instead of creating a duplicate; :func:`align_to` copies the stored
  identity fields when only a platform key matched, so the store's identity check
  agrees.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from snoozehire.contracts.jobs import (
    ApplyRouteKind,
    JobPosting,
    Opportunity,
    SourceRef,
    WorkMode,
)

from .normalize import platform_keys

__all__ = ["ExistingIndex", "align_to", "dedupe", "merge_postings", "same_job"]


def same_job(a: JobPosting, b: JobPosting) -> bool:
    """True when ``a`` and ``b`` describe the same job (X8)."""
    if platform_keys(a) & platform_keys(b):
        return True
    return a.identity().matches(b.identity())


def _ref_key(ref: SourceRef) -> tuple[str, str | None, str | None]:
    return (ref.source.value, ref.source_job_id, ref.url)


def _merged_refs(first: Sequence[SourceRef], second: Sequence[SourceRef]) -> list[SourceRef]:
    seen: set[tuple[str, str | None, str | None]] = set()
    out: list[SourceRef] = []
    for ref in (*first, *second):
        key = _ref_key(ref)
        if key not in seen:
            seen.add(key)
            out.append(ref)
    return out


def merge_postings(primary: JobPosting, other: JobPosting) -> JobPosting:
    """Merge ``other`` into ``primary``: every source ref is kept, empty fields are filled
    from ``other``, and the longer JD wins (E1, D4). The result is re-validated."""
    data: dict[str, Any] = primary.model_dump()
    extra: dict[str, Any] = other.model_dump()
    data["source_refs"] = [
        r.model_dump() for r in _merged_refs(primary.source_refs, other.source_refs)
    ]
    if len(other.description) > len(primary.description):
        data["description"] = extra["description"]
        data["description_language"] = extra["description_language"]
    for name in (
        "company_about",
        "requisition_id",
        "salary",
        "seniority",
        "employment_type",
        "description_language",
    ):
        if data.get(name) is None and extra.get(name) is not None:
            data[name] = extra[name]
    if not primary.locations and other.locations:
        data["locations"] = extra["locations"]
    if primary.work_mode is WorkMode.UNKNOWN:
        data["work_mode"] = extra["work_mode"]
    if primary.apply_route.kind is ApplyRouteKind.UNKNOWN or (
        primary.apply_route.url is None and other.apply_route.url is not None
    ):
        data["apply_route"] = extra["apply_route"]
    if primary.posted_at is None or (
        other.posted_at is not None and other.posted_at < primary.posted_at
    ):
        data["posted_at"] = extra["posted_at"] or data["posted_at"]
    data["extras"] = {**other.extras, **primary.extras}
    return JobPosting.model_validate(data)


def dedupe(postings: Iterable[JobPosting]) -> list[JobPosting]:
    """Merge duplicates within one batch, keeping first-seen order (X8)."""
    merged: list[JobPosting] = []
    for posting in postings:
        for index, kept in enumerate(merged):
            if same_job(kept, posting):
                merged[index] = merge_postings(kept, posting)
                break
        else:
            merged.append(posting)
    return merged


class ExistingIndex:
    """The member's stored opportunities, indexed for X8 matching."""

    def __init__(self, opportunities: Iterable[Opportunity] = ()) -> None:
        self._by_key: dict[str, Opportunity] = {}
        self._by_company: dict[str, list[Opportunity]] = {}
        for opp in opportunities:
            self.add(opp)

    def add(self, opportunity: Opportunity) -> None:
        """Index (or re-index) one opportunity."""
        for key in platform_keys(opportunity.posting):
            self._by_key[key] = opportunity
        bucket = self._by_company.setdefault(opportunity.identity.company, [])
        bucket[:] = [o for o in bucket if o.id != opportunity.id]
        bucket.append(opportunity)

    def find(self, posting: JobPosting) -> Opportunity | None:
        """The stored opportunity ``posting`` belongs to, or None (X8)."""
        for key in sorted(platform_keys(posting)):
            found = self._by_key.get(key)
            if found is not None:
                return found
        identity = posting.identity()
        for opp in self._by_company.get(identity.company, []):
            if opp.identity.matches(identity):
                return opp
        return None

    def company(self, normalized_company: str) -> list[Opportunity]:
        """Stored opportunities at one (normalised) company."""
        return list(self._by_company.get(normalized_company, []))

    def __len__(self) -> int:
        return sum(len(v) for v in self._by_company.values())


def align_to(posting: JobPosting, existing: Opportunity) -> JobPosting:
    """Make ``posting`` carry ``existing``'s identity fields when they describe the same
    job only by platform key (a renamed company or retitled card), so the store's
    identity match merges them instead of creating a duplicate (X8)."""
    if existing.identity.matches(posting.identity()):
        return posting
    data: dict[str, Any] = posting.model_dump()
    data["company"] = existing.posting.company
    data["title"] = existing.posting.title
    data["requisition_id"] = existing.posting.requisition_id
    return JobPosting.model_validate(data)
