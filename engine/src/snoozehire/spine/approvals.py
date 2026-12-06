"""Sites the member allowed for one employer's applications: approve once (ADR-0005).

A run is pinned to its apply host, the employer's own domain and its portal's hosts. Some
employers sign in on another domain of theirs: An employer's Apply goes from ``example.jobs``
to an identity service on ``example.dev``. The gated session refuses that navigation and
records the host itself, so the job parks as ``site_not_allowed`` with that host taken
from the browser, never from a model's words (S3). One click in Needs attention allows
the domain **for that employer only** and continues the job; every later job of the same
employer is pinned to it too, and the member can remove it on the Settings page.

What can be allowed (:func:`approvable_domain`): the refused host's registrable domain
when that whole domain belongs to one owner (``example.dev``), else the exact host (a
multi-tenant ATS or a platform that hosts anyone's pages). Never LinkedIn, an IP address
or a loopback host. Every change is a new version (``<member>/site_approvals/v0001.json``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import AwareDatetime, Field

from snoozehire.browser.hosts import (
    employer_domain,
    host_matches,
    host_of,
    is_loopback_host,
    on_job_platform,
    owner_name,
)
from snoozehire.contracts._base import ContractModel, MemberId, utc_now
from snoozehire.mail.domains import registrable_domain
from snoozehire.profile.store import VersionedJsonStore

__all__ = [
    "MAX_APPROVALS_PER_SITE",
    "FileSiteApprovals",
    "SiteApprovals",
    "approvable_domain",
    "approval_site",
    "auto_allowable",
]

MAX_APPROVALS_PER_SITE = 8
_NEVER = (
    "linkedin.com",
    "licdn.com",
    # Social sign-ins: the engine never signs in with the member's own accounts there.
    "accounts.google.com",
    "appleid.apple.com",
    "facebook.com",
    "x.com",
    "twitter.com",
    "github.com",
)


class SiteApprovals(ContractModel):
    """One version of a member's approvals: employer site -> allowed domains."""

    version: int = 0
    sites: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])
    updated_at: AwareDatetime = Field(default_factory=utc_now)
    note: str = ""


def approval_site(apply_url: str) -> str | None:
    """The employer site approvals are kept under: the apply host's own registrable
    domain (``example.jobs``), else the apply host itself (a tenant on an ATS)."""
    host = host_of(apply_url)
    if not host:
        return None
    return employer_domain(host) or host


def approvable_domain(host: str) -> str | None:
    """What allowing ``host`` allows (see the module docstring); None when it may never
    be allowed."""
    host = host.strip().strip(".").lower()
    if not host or "." not in host or is_loopback_host(host):
        return None
    if registrable_domain(host) is None:
        return None  # an IP address, or a public suffix on its own
    if any(host_matches(host, never) for never in _NEVER):
        return None
    if on_job_platform(host):
        return host  # one employer's tenant on a hiring platform, never the platform
    return employer_domain(host) or host


_GENERIC_LABELS = frozenset(
    {
        "jobs", "job", "careers", "career", "apply", "login", "logon", "signin", "auth",
        "sso", "id", "idp", "hr", "work", "talent", "hire", "hiring", "recruit",
        "recruiting", "team", "people", "portal", "account", "accounts", "secure", "my",
        "app", "apps", "web", "online", "global", "group", "corp", "company", "inc",
        "cloud", "mail", "email", "home", "site", "www",
    }
)  # fmt: skip
"""Names too generic to say two domains belong to one owner."""


def auto_allowable(host: str, apply_url: str, company: str | None = None) -> str | None:
    """The domain approve-once may allow **without asking** (the opt-in
    ``autonomy.allow_employer_domains``), or None. Either:

    * **the employer's own other domain.** The employer's apply host has a whole domain
      of its own (not a tenant on an ATS or a platform), and so does the refused host
      (not a shared sign-in service). Both domains carry the same name (``example.jobs``
      and ``example.dev``; or both sit under the brand TLD named for ``company``:
      ``group.bnpparibas`` and ``hr.bnpparibas``, see
      :func:`~snoozehire.browser.hosts.owner_name`), at least 4 letters long and not a
      generic word (``jobs``, ``login``, ``careers``...), and the refused domain is not
      the employer's own domain again (that one is pinned already);
    * **the employer's tenant on a hiring platform** (``acme.taleo.net``,
      ``career2.sapsf.com``: :func:`~snoozehire.browser.hosts.on_job_platform`), where an
      employer's apply flow normally goes. Only that exact host is allowed, never the
      platform.

    The host itself comes from the browser's record of refused navigations and links,
    never from a model's words (S3)."""
    if on_job_platform(host.strip().strip(".").lower()):
        return approvable_domain(host)
    domain = approvable_domain(host)
    widened = employer_domain(host.strip().strip(".").lower())
    apply_host = host_of(apply_url)
    site = employer_domain(apply_host) if apply_host else None
    if domain is None or widened is None or domain != widened or site is None or domain == site:
        return None
    label = owner_name(host, apply_host, company)
    if label is None or len(label) < 4 or label in _GENERIC_LABELS:
        return None
    return domain


class FileSiteApprovals:
    """Versioned approvals per member, under ``<root>/<member>/site_approvals/``."""

    def __init__(self, root: Path) -> None:
        self._store = VersionedJsonStore(root, "site_approvals", SiteApprovals)

    async def all(self, member_id: MemberId) -> dict[str, list[str]]:
        """Every employer site with its allowed domains."""
        latest = await asyncio.to_thread(self._store.latest, member_id)
        return {k: list(v) for k, v in latest.sites.items()} if latest else {}

    async def for_site(self, member_id: MemberId, site: str | None) -> list[str]:
        """The domains allowed for ``site``; empty without one."""
        if not site:
            return []
        return (await self.all(member_id)).get(site.lower(), [])

    async def approve(self, member_id: MemberId, site: str, host: str) -> str:
        """Allow ``host`` (as :func:`approvable_domain` widens it) for ``site``; returns
        the allowed domain. Raises ValueError for a host that may never be allowed."""
        domain = approvable_domain(host)
        if domain is None:
            msg = f"{host!r} cannot be allowed"
            raise ValueError(msg)
        site = site.strip().lower()
        sites = await self.all(member_id)
        current = sites.get(site, [])
        if domain in current:
            return domain
        if len(current) >= MAX_APPROVALS_PER_SITE:
            msg = f"{site} already has {MAX_APPROVALS_PER_SITE} allowed sites"
            raise ValueError(msg)
        sites[site] = [*current, domain]
        await self._save(member_id, sites, f"allowed {domain} for {site}")
        return domain

    async def revoke(self, member_id: MemberId, site: str, domain: str) -> bool:
        """Remove one approval; False when it was not there."""
        site, domain = site.strip().lower(), domain.strip().lower()
        sites = await self.all(member_id)
        current = sites.get(site, [])
        if domain not in current:
            return False
        remaining = [d for d in current if d != domain]
        if remaining:
            sites[site] = remaining
        else:
            del sites[site]
        await self._save(member_id, sites, f"removed {domain} for {site}")
        return True

    async def _save(self, member_id: MemberId, sites: dict[str, list[str]], note: str) -> None:
        document = SiteApprovals(sites=sites, updated_at=utc_now(), note=note[:200])
        await asyncio.to_thread(self._store.save_next, member_id, document)
