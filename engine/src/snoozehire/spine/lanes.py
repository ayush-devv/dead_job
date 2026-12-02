"""Queue lanes and keys: one LinkedIn job per member, a server-wide limit (S1, TM7).

Every job workflow goes on one queue whose global concurrency is the server limit
(``ServerConfig.server_concurrency``, default 3). The queue is partitioned with a
per-partition limit of 1:

* a **LinkedIn** job uses the partition ``<member>:linkedin``, so a member never runs
  two LinkedIn jobs at once (S1: one shared LinkedIn session and budget);
* a **Naukri** job uses ``<member>:naukri`` for the same reason (its Apply clicks are
  paced and counted per member);
* any other job uses its own partition ``<member>:job:<opportunity>``, so it is limited
  only by the server-wide limit; members run in parallel (TM7).

The deduplication key ``<member>:<opportunity>`` keeps at most one *active* workflow per
opportunity; a new one can start once it finished (for example after the member
resolved a park, H9).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.config import ServerConfig
from snoozehire.contracts.jobs import ApplyRouteKind, JobPosting, PortalKind

__all__ = [
    "JOB_QUEUE",
    "Lane",
    "QueueLimits",
    "dedup_key",
    "lane_for",
    "partition_key",
]

JOB_QUEUE = "snoozehire_jobs"
"""The DBOS queue every job workflow is enqueued on."""


class Lane(StrEnum):
    """Which concurrency lane a job uses."""

    LINKEDIN = "linkedin"
    NAUKRI = "naukri"
    PORTAL = "portal"


@dataclass(frozen=True, slots=True)
class QueueLimits:
    """Concurrency limits (TM7, S1)."""

    server_concurrency: int = 3
    per_member_linkedin: int = 1

    @classmethod
    def from_server(cls, server: ServerConfig) -> QueueLimits:
        """Read the limits from the team-server config."""
        return cls(
            server_concurrency=server.server_concurrency,
            per_member_linkedin=server.per_member_linkedin_concurrency,
        )


def _on_host(url: str | None, site: str) -> bool:
    if not url:
        return False
    host = (urlsplit(url).hostname or "").lower()
    return host == site or host.endswith(f".{site}")


def lane_for(posting: JobPosting) -> Lane:
    """LinkedIn Easy Apply, LinkedIn-portal and linkedin.com jobs share the LinkedIn lane;
    Naukri jobs share the Naukri lane (one at a time per member, paced, S1)."""
    route = posting.apply_route
    if (
        route.kind is ApplyRouteKind.LINKEDIN_EASY_APPLY
        or route.portal is PortalKind.LINKEDIN
        or _on_host(route.url, "linkedin.com")
    ):
        return Lane.LINKEDIN
    if route.portal is PortalKind.NAUKRI or _on_host(route.url, "naukri.com"):
        return Lane.NAUKRI
    return Lane.PORTAL


def partition_key(member_id: MemberId, lane: Lane, opportunity_id: OpportunityId) -> str:
    """The queue partition for one job (see the module docstring)."""
    if lane is Lane.LINKEDIN:
        return f"{member_id}:linkedin"
    if lane is Lane.NAUKRI:
        return f"{member_id}:naukri"
    return f"{member_id}:job:{opportunity_id}"


def dedup_key(member_id: MemberId, opportunity_id: OpportunityId) -> str:
    """At most one active workflow per opportunity."""
    return f"{member_id}:{opportunity_id}"
