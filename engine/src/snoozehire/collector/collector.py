"""The passive collector: one budgeted scan of recent LinkedIn hiring posts (D1-D5, S1, S7).

A scan:

1. charges one ``post_scans_per_day`` unit through the policy layer (S1; also stops
   on the kill switch or a pause, H7);
2. reads post-search result pages (``"hiring" + role``, newest first, last 24 hours)
   or the feed through :class:`~snoozehire.collector.linkedin.BudgetedLinkedIn`, which
   charges every page load and scroll to the shared LinkedIn action budget and pauses
   everything on an account warning (S7);
3. parses posts deterministically, stops at ``posts_per_scan``, skips posts already
   decided (D4 dedup), classifies new ones with the tool-less step, routes them, and
   logs every post with its decision and reason (D4).
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from urllib.parse import quote

from pydantic import Field

from snoozehire.contracts._base import ContractModel, utc_now
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import AccountHealthWarning
from snoozehire.contracts.jobs import SourceKind
from snoozehire.contracts.policy import BudgetCharge, BudgetKind, ModuleName, PolicyService

from ._types import Clock
from .classifier import PostClassifier
from .linkedin import ActionRefused, BudgetedLinkedIn, LinkedInSignedOut, Pacing, PageSource
from .posts import LinkedInPost, parse_posts
from .routing import PostRouter
from .store import PostDecision, PostRecord, PostRoute, PostStore

__all__ = [
    "PostCollector",
    "ScanReport",
    "ScanStatus",
    "feed_url",
    "queries_from_config",
    "search_url",
]

LINKEDIN_BASE = "https://www.linkedin.com"


class ScanStatus(StrEnum):
    """How a scan ended; ``blocked`` is never confused with zero results (BF16)."""

    OK = "ok"
    ZERO_RESULTS = "zero_results"
    BUDGET_EXHAUSTED = "budget_exhausted"
    REFUSED = "refused"
    BLOCKED = "blocked"
    SIGNED_OUT = "signed_out"
    DISABLED = "disabled"


class ScanReport(ContractModel):
    """What one scan did (run report, PR-6)."""

    status: ScanStatus
    queries: list[str] = Field(default_factory=list[str])
    pages_read: int = 0
    actions_used: int = 0
    posts_seen: int = 0
    posts_new: int = 0
    posts_repeat: int = 0
    routes: dict[PostRoute, int] = Field(default_factory=dict[PostRoute, int])
    decisions: list[PostDecision] = Field(default_factory=list[PostDecision])
    detail: str = ""


def search_url(query: str, *, base: str = LINKEDIN_BASE, recency: str = "past-24h") -> str:
    """LinkedIn post-search URL for ``query``, newest first (D1)."""
    return (
        f"{base.rstrip('/')}/search/results/content/?keywords={quote(query)}"
        f"&datePosted=%22{recency}%22&sortBy=%22date_posted%22"
    )


def feed_url(*, base: str = LINKEDIN_BASE) -> str:
    """The member's home feed (D1 "feed scrolling")."""
    return f"{base.rstrip('/')}/feed/"


def queries_from_config(config: SnoozeHireConfig) -> list[str]:
    """Post-search queries: ``"hiring <keyword>"`` for every enabled post search, with the
    search's locations appended when it has any (LOC1, LOC6; results are re-screened)."""
    queries: list[str] = []
    for search in config.searches:
        if not search.enabled or search.source is not SourceKind.LINKEDIN_POST:
            continue
        for keyword in search.keywords:
            base = keyword if keyword.lower().startswith("hiring") else f"hiring {keyword}"
            if search.locations:
                queries.extend(f"{base} {loc}" for loc in search.locations)
            else:
                queries.append(base)
    return list(dict.fromkeys(q.strip() for q in queries if q.strip()))


class PostCollector:
    """Runs one collector scan for one member."""

    def __init__(
        self,
        *,
        pages: PageSource,
        policy: PolicyService,
        store: PostStore,
        classifier: PostClassifier,
        router: PostRouter,
        pacing: Pacing | None = None,
        clock: Clock = utc_now,
        base_url: str = LINKEDIN_BASE,
        allowed_hosts: Sequence[str] = ("linkedin.com",),
    ) -> None:
        self._pages = pages
        self._policy = policy
        self._store = store
        self._classifier = classifier
        self._router = router
        self._pacing = pacing
        self._clock = clock
        self._base = base_url
        self._hosts = tuple(allowed_hosts)

    async def scan(
        self,
        member_id: str,
        *,
        queries: Sequence[str] = (),
        posts_per_scan: int = 100,
        scrolls_per_page: int = 3,
        use_feed: bool = False,
    ) -> ScanReport:
        """Run one scan. Never raises for budget, pause, kill-switch or account problems:
        they end the scan with a status (the warning also pauses the LinkedIn modules)."""
        urls = [search_url(q, base=self._base) for q in queries]
        if use_feed or not urls:
            urls.append(feed_url(base=self._base))
        report = ScanReport(status=ScanStatus.OK, queries=list(queries))
        decision = await self._policy.charge(
            member_id, ModuleName.COLLECTOR, [BudgetCharge(kind=BudgetKind.POST_SCANS_PER_DAY)]
        )
        if not decision.allowed:
            report.status = ScanStatus.REFUSED
            report.detail = decision.detail or (decision.refusal.value if decision.refusal else "")
            return report
        linkedin = BudgetedLinkedIn(
            self._pages,
            policy=self._policy,
            member_id=member_id,
            module=ModuleName.COLLECTOR,
            pacing=self._pacing,
            allowed_hosts=self._hosts,
        )
        try:
            for url in urls:
                if report.posts_seen >= posts_per_scan:
                    break
                snapshot = await linkedin.fetch(url, scrolls=scrolls_per_page)
                posts = parse_posts(snapshot.html, now=self._clock(), base_url=self._base)
                for post in posts:
                    if report.posts_seen >= posts_per_scan:
                        break
                    await self._handle(member_id, post, report)
        except ActionRefused as exc:
            report.status = ScanStatus.BUDGET_EXHAUSTED
            report.detail = exc.message
        except AccountHealthWarning as exc:
            report.status = ScanStatus.BLOCKED
            report.detail = exc.message
        except LinkedInSignedOut as exc:
            report.status = ScanStatus.SIGNED_OUT
            report.detail = exc.message
        report.pages_read = linkedin.pages_read
        report.actions_used = linkedin.actions_used
        if report.status is ScanStatus.OK and report.posts_seen == 0:
            report.status = ScanStatus.ZERO_RESULTS
        return report

    async def _handle(self, member_id: str, post: LinkedInPost, report: ScanReport) -> None:
        report.posts_seen += 1
        now = self._clock()
        existing = await self._store.get(member_id, post.post_id)
        if existing is not None and existing.decision.final:
            report.posts_repeat += 1
            await self._store.save(
                existing.model_copy(
                    update={"last_seen_at": now, "times_seen": existing.times_seen + 1}
                )
            )
            return
        report.posts_new += 1
        assessment = await self._classifier.classify(member_id, post)
        decision = await self._router.route(member_id, post, assessment)
        record = PostRecord(
            member_id=member_id,
            post=post,
            assessment=assessment,
            decision=decision,
            first_seen_at=existing.first_seen_at if existing else now,
            last_seen_at=now,
            times_seen=existing.times_seen + 1 if existing else 1,
        )
        await self._store.save(record)
        report.decisions.append(decision)
        report.routes[decision.route] = report.routes.get(decision.route, 0) + 1
