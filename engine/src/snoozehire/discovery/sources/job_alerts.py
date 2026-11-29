"""LinkedIn job-alert emails as a discovery source (BF21, X1, S1).

The member's LinkedIn job alerts arrive in Gmail. Reading them finds jobs with **no
LinkedIn page loads**: mail is fetched read-only (``BODY.PEEK``, M4) through the mail
connector, from the alert senders only, within a short look-back window. Alerts that
cannot be opened yet (budget spent) are found again on the next run while they are
inside the window.

Email content is untrusted (S3). It is parsed deterministically for job links, titles,
companies and locations; no model reads it and nothing in it is followed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from bs4 import BeautifulSoup, Tag

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    DiscoveryResult,
    DiscoveryStatus,
    SearchQuery,
    SourceContext,
)
from snoozehire.contracts.connectors import MailConnector, MailFilter, MailMessage
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    PortalKind,
    SourceKind,
    SourceRef,
)
from snoozehire.screening.locations import LocationResolver

from ..guard import ensure_running
from ..normalize import LINKEDIN_JOB_ID
from .linkedin_search import EASY_APPLY_EXTRA, JD_FETCHED_EXTRA

__all__ = [
    "LINKEDIN_ALERT_SENDERS",
    "AlertJob",
    "JobAlertEmailSource",
    "parse_linkedin_alert",
]

LINKEDIN_ALERT_SENDERS: tuple[str, ...] = (
    "jobalerts-noreply@linkedin.com",
    "jobs-noreply@linkedin.com",
    "jobs-listings@linkedin.com",
)
"""Senders of LinkedIn job alerts. Mail from anyone else is ignored."""

_JOB_LINK = re.compile(
    r"https?://(?:[a-z]+\.)?linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#\s]*?-)?(\d{6,})"
)
_NOISE = re.compile(
    r"^(?:easy apply|actively recruiting|promoted|be an early applicant|view job|view jobs|"
    r"apply now|apply|see all jobs|see more jobs|new|\d+ applicants?|over \d+ applicants|"
    r"\d+ (?:school )?alumni|\d+ connections?|.*\bago|apply with (?:resume|your profile).*|"
    r"fast growing|top applicant|in your network|.*\blogo)$",
    re.IGNORECASE,
)
_SEPARATOR = re.compile(r"\s+[·•|]\s+")


@dataclass(frozen=True, slots=True)
class AlertJob:
    """One job listed in an alert email."""

    job_id: str
    title: str
    company: str
    location: str


def _useful(line: str) -> bool:
    return bool(line.strip()) and not _NOISE.match(line.strip())


def _split_company(lines: list[str]) -> tuple[str, str]:
    if not lines:
        return "", ""
    first = lines[0]
    parts = _SEPARATOR.split(first)
    if len(parts) >= 2:
        return parts[0].strip(), parts[1].strip()
    return first.strip(), (lines[1].strip() if len(lines) > 1 else "")


def _ids_in(tag: Tag) -> set[str]:
    ids: set[str] = set()
    for link in tag.select("a[href]"):
        href = link.get("href")
        match = _JOB_LINK.search(href if isinstance(href, str) else "")
        if match:
            ids.add(match.group(1))
    return ids


def _parse_html(html: str) -> list[AlertJob]:
    soup = BeautifulSoup(html, "lxml")
    anchors: dict[str, list[Tag]] = {}
    for link in soup.select("a[href]"):
        href = link.get("href")
        match = _JOB_LINK.search(href if isinstance(href, str) else "")
        if match:
            anchors.setdefault(match.group(1), []).append(link)
    jobs: list[AlertJob] = []
    for job_id, links in anchors.items():
        container: Tag = links[0]
        while isinstance(container.parent, Tag) and not (_ids_in(container.parent) - {job_id}):
            container = container.parent
        titles = [t for t in (a.get_text(" ", strip=True) for a in links) if _useful(t)]
        if not titles:
            continue
        title = titles[0]
        lines = [s for s in container.stripped_strings if _useful(s) and s != title]
        company, location = _split_company(lines)
        if company:
            jobs.append(AlertJob(job_id, title, company, location))
    return jobs


def _parse_text(text: str) -> list[AlertJob]:
    lines = [line.strip() for line in text.splitlines()]
    jobs: list[AlertJob] = []
    seen: set[str] = set()
    for index, line in enumerate(lines):
        match = _JOB_LINK.search(line)
        if not match or match.group(1) in seen:
            continue
        before = [
            b for b in lines[max(0, index - 6) : index] if _useful(b) and not _JOB_LINK.search(b)
        ]
        before = [b for b in before if not b.lower().startswith(("view job", "apply"))]
        if len(before) < 2:
            continue
        block = before[-3:] if len(before) >= 3 else before
        title = block[0]
        company, location = _split_company(block[1:])
        seen.add(match.group(1))
        jobs.append(AlertJob(match.group(1), title, company, location))
    return jobs


def parse_linkedin_alert(message: MailMessage) -> list[AlertJob]:
    """Jobs listed in one LinkedIn job-alert email (HTML first, plain text as fallback)."""
    jobs = _parse_html(message.html) if message.html else []
    return jobs or _parse_text(message.text)


class JobAlertEmailSource:
    """LinkedIn job-alert emails (BF21). Implements ``SourceAdapter``.

    The member's alerts already encode their search, so keywords in the saved search are
    not applied here; screening applies every rule afterwards.
    """

    name = "job_alert_email"
    kind = SourceKind.JOB_ALERT_EMAIL
    contract_version = CONTRACT_VERSION

    def __init__(
        self,
        mail: MailConnector,
        *,
        lookback_days: int = 3,
        senders: Sequence[str] = LINKEDIN_ALERT_SENDERS,
        resolver: LocationResolver | None = None,
        max_messages: int = 200,
        linkedin_base: str = "https://www.linkedin.com",
    ) -> None:
        if lookback_days < 1:
            msg = "lookback_days must be at least 1"
            raise ValueError(msg)
        self._mail = mail
        self._lookback = timedelta(days=lookback_days)
        self._senders = tuple(s.strip().lower() for s in senders)
        self._resolver = resolver or LocationResolver()
        self._max = max_messages
        self._base = linkedin_base.rstrip("/")

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        """Read recent alert emails; never raises for mailbox errors."""
        del query
        await ensure_running(ctx.policy, ctx.member_id)
        mail_filter = MailFilter(
            since=ctx.now - self._lookback,
            sender_addresses=list(self._senders),
            max_messages=self._max,
        )
        try:
            messages = await self._mail.fetch_job_mail(mail_filter)
        except Exception as exc:  # the connector failed; report, do not crash the run
            return DiscoveryResult(
                source=self.name,
                status=DiscoveryStatus.ERROR,
                detail=f"mailbox: {type(exc).__name__}: {exc}",
            )
        postings: dict[str, JobPosting] = {}
        read = 0
        for message in messages:
            if message.from_address.strip().lower() not in self._senders:
                continue  # the filter is the connector's job, but never trust it blindly
            read += 1
            for job in parse_linkedin_alert(message):
                postings.setdefault(job.job_id, self._posting(job, message, ctx.now))
        found = list(postings.values())
        return DiscoveryResult(
            source=self.name,
            status=DiscoveryStatus.OK if found else DiscoveryStatus.ZERO_RESULTS,
            postings=found,
            pages_fetched=read,
            detail=f"{read} alert email(s) read",
        )

    def _posting(self, job: AlertJob, message: MailMessage, now: datetime) -> JobPosting:
        url = f"{self._base}/jobs/view/{job.job_id}/"
        return JobPosting(
            title=job.title[:512],
            company=job.company[:512],
            locations=self._resolver.parse(job.location) if job.location else [],
            apply_route=ApplyRoute(
                kind=ApplyRouteKind.UNKNOWN, url=url, portal=PortalKind.LINKEDIN
            ),
            source_refs=[
                SourceRef(
                    source=SourceKind.JOB_ALERT_EMAIL,
                    source_job_id=job.job_id,
                    url=url,
                    seen_at=now,
                )
            ],
            posted_at=message.received_at,
            extras={
                LINKEDIN_JOB_ID: job.job_id,
                JD_FETCHED_EXTRA: "false",
                EASY_APPLY_EXTRA: "unknown",
                "alert_message_id": message.message_id[:200],
            },
        )
