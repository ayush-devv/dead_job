"""Which mail the job-mail monitor fetches (E3, M4): ATS senders, LinkedIn, the
companies the member applied to, plus job-related subject keywords.

Generic lists only; nothing here comes from anyone's mailbox.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from urllib.parse import urlsplit

from snoozehire.contracts.connectors import MailFilter
from snoozehire.contracts.jobs import Opportunity

from .parse import domain_matches

__all__ = [
    "ATS_SENDER_DOMAINS",
    "JOB_SUBJECT_KEYWORDS",
    "LINKEDIN_DOMAINS",
    "build_job_mail_filter",
    "company_domain",
    "is_linkedin",
    "registrable_domain",
]

ATS_SENDER_DOMAINS: tuple[str, ...] = (
    "myworkday.com",
    "workday.com",
    "greenhouse-mail.io",
    "greenhouse.io",
    "hire.lever.co",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "icims.com",
    "taleo.net",
    "workablemail.com",
    "workable.com",
    "successfactors.com",
    "jobvite.com",
    "bamboohr.com",
    "recruitee.com",
    "teamtailor.com",
    "breezy.hr",
    "personio.com",
    "keka.com",
    "kekamail.com",
    "naukri.com",
)
"""Applicant-tracking systems that send application mail on a company's behalf."""

LINKEDIN_DOMAINS: tuple[str, ...] = ("linkedin.com",)

JOB_SUBJECT_KEYWORDS: tuple[str, ...] = (
    "application",
    "applied",
    "applying",
    "interview",
    "assessment",
    "candidate",
    "candidacy",
    "offer",
    "position",
    "recruit",
    "hiring",
    "next step",
    "unfortunately",
    "shortlisted",
    "opportunity",
    "coding challenge",
    "take-home",
)
"""Subject keywords that make any sender's mail worth a look."""

_SECOND_LEVEL = frozenset({"co", "com", "net", "org", "ac", "gov", "edu"})


def registrable_domain(host: str) -> str:
    """Approximate registrable domain: ``careers.acme.co.uk`` -> ``acme.co.uk``."""
    parts = [p for p in host.lower().strip(".").split(".") if p]
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_linkedin(domain: str) -> bool:
    """True for LinkedIn's mail domains."""
    return any(domain_matches(domain, d) for d in LINKEDIN_DOMAINS)


def company_domain(opportunity: Opportunity) -> str | None:
    """The company's own mail domain guessed from the apply URL, or None when the job is
    on an ATS or LinkedIn (their domains are already in the filter)."""
    url = opportunity.posting.apply_route.url
    if not url:
        return None
    host = (urlsplit(url).hostname or "").lower()
    if not host or host.replace(".", "").isdigit() or host == "localhost":
        return None
    if any(domain_matches(host, d) for d in (*ATS_SENDER_DOMAINS, *LINKEDIN_DOMAINS)):
        return None
    return registrable_domain(host)


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(v.strip().lower() for v in values if v and v.strip()))


def build_job_mail_filter(
    since: datetime,
    opportunities: Sequence[Opportunity] = (),
    *,
    extra_domains: Sequence[str] = (),
    extra_addresses: Sequence[str] = (),
    max_messages: int = 200,
) -> MailFilter:
    """The monitor's filter: ATS and LinkedIn senders, the member's companies' domains,
    extra senders (e.g. outreach contacts) and job subject keywords (E3)."""
    company_domains = (company_domain(o) for o in opportunities)
    domains = _unique(
        [*ATS_SENDER_DOMAINS, *LINKEDIN_DOMAINS, *(d for d in company_domains if d), *extra_domains]
    )
    return MailFilter(
        since=since,
        sender_addresses=_unique(extra_addresses),
        sender_domains=domains,
        subject_keywords=list(JOB_SUBJECT_KEYWORDS),
        max_messages=max_messages,
    )
