"""Ghost and repost observations (BF20, A4, E1).

These are **observations, not verdicts**: they are attached to the screening decision so
the member sees them, and they never change eligibility. Signals:

* ``stale_posting``: posted more than 30 days ago.
* ``repost``: the source marks it reposted, or the same role appeared again under a new
  job ID of the same source at least a day later.
* ``duplicate_requisition``: one source lists the same job under several IDs at once.
* ``ghost_suspected``: listed for more than 60 days, or "talent pool"-style wording.
* ``aggregator``: a staffing firm or job aggregator, not the employer.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from snoozehire.contracts.jobs import JobPosting, Observation, ObservationKind, SourceKind

from .normalize import host_matches, host_of

__all__ = ["GHOST_DAYS", "REPOSTED_EXTRA", "STALE_DAYS", "observe"]

STALE_DAYS = 30
"""A posting older than this is stale `[A]`."""
GHOST_DAYS = 60
"""A posting listed longer than this may be a ghost job `[A]`."""
REPOSTED_EXTRA = "reposted"
"""``JobPosting.extras`` flag a source sets to ``"true"`` when it shows "Reposted"."""

_EVERGREEN = re.compile(
    r"\b(?:talent pool|talent community|future opportunit(?:y|ies)|pipeline (?:role|requisition|"
    r"position)|evergreen (?:role|requisition|position)|always (?:looking|hiring)|"
    r"general application|expression of interest|speculative application)\b",
    re.IGNORECASE,
)
_AGENCY_COMPANY = re.compile(
    r"\b(?:staffing|recruitment|recruiting agency|manpower|placements?|hr solutions|"
    r"talent solutions|headhunt(?:ers|ing)?)\b",
    re.IGNORECASE,
)
_AGENCY_TEXT = re.compile(
    r"\b(?:on behalf of (?:our|a) client|our client is|for one of our clients|"
    r"for (?:a|our) (?:leading|reputed|esteemed) client)\b",
    re.IGNORECASE,
)
_AGGREGATOR_HOSTS = (
    "jooble.org",
    "adzuna.com",
    "talent.com",
    "jobrapido.com",
    "careerjet.com",
    "simplyhired.com",
    "jobisjob.com",
)


def _first_seen(posting: JobPosting) -> datetime:
    return min(ref.seen_at for ref in posting.source_refs)


def _listing_ids(posting: JobPosting) -> dict[SourceKind, list[tuple[str, datetime]]]:
    by_source: dict[SourceKind, dict[str, datetime]] = {}
    for ref in posting.source_refs:
        if not ref.source_job_id:
            continue
        ids = by_source.setdefault(ref.source, {})
        key = ref.source_job_id.strip().lower()
        ids[key] = min(ids.get(key, ref.seen_at), ref.seen_at)
    return {source: sorted(ids.items(), key=lambda kv: kv[1]) for source, ids in by_source.items()}


def observe(posting: JobPosting, *, now: datetime) -> list[Observation]:
    """Ghost/repost observations for ``posting`` (BF20). Never a verdict."""
    out: list[Observation] = []
    age = now - posting.posted_at if posting.posted_at else None
    listed = now - _first_seen(posting)
    if age is not None and age > timedelta(days=STALE_DAYS):
        out.append(
            Observation(
                kind=ObservationKind.STALE_POSTING,
                detail=f"posted {age.days} days ago",
                observed_at=now,
            )
        )
    reposted = posting.extras.get(REPOSTED_EXTRA) == "true"
    for source, ids in _listing_ids(posting).items():
        if len(ids) < 2:
            continue
        spread = ids[-1][1] - ids[0][1]
        if spread >= timedelta(days=1):
            reposted = True
            out.append(
                Observation(
                    kind=ObservationKind.REPOST,
                    detail=f"listed again on {source.value} under {len(ids)} job IDs "
                    f"over {spread.days} days",
                    observed_at=now,
                )
            )
        else:
            out.append(
                Observation(
                    kind=ObservationKind.DUPLICATE_REQUISITION,
                    detail=f"{source.value} lists this job under {len(ids)} IDs",
                    observed_at=now,
                )
            )
    if reposted and not any(o.kind is ObservationKind.REPOST for o in out):
        out.append(
            Observation(
                kind=ObservationKind.REPOST, detail="the source marks it reposted", observed_at=now
            )
        )
    ghost_reasons: list[str] = []
    longest = max(age or timedelta(0), listed)
    if longest > timedelta(days=GHOST_DAYS):
        ghost_reasons.append(f"listed for {longest.days} days")
    evergreen = _EVERGREEN.search(posting.description)
    if evergreen:
        ghost_reasons.append(f"'{evergreen.group(0)}' wording")
    if ghost_reasons:
        out.append(
            Observation(
                kind=ObservationKind.GHOST_SUSPECTED,
                detail="; ".join(ghost_reasons),
                observed_at=now,
            )
        )
    aggregator = _aggregator_reason(posting)
    if aggregator:
        out.append(Observation(kind=ObservationKind.AGGREGATOR, detail=aggregator, observed_at=now))
    return out


def _aggregator_reason(posting: JobPosting) -> str | None:
    company = _AGENCY_COMPANY.search(posting.company)
    if company:
        return f"company name suggests an agency ('{company.group(0)}')"
    text = _AGENCY_TEXT.search(f"{posting.description}\n{posting.company_about or ''}")
    if text:
        return f"posted for a client ('{text.group(0)}')"
    host = host_of(posting.apply_route.url)
    if any(host_matches(host, domain) for domain in _AGGREGATOR_HOSTS):
        return f"apply link goes to an aggregator ({host})"
    return None
