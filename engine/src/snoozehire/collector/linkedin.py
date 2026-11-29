"""LinkedIn page access for the post collector and the inbox reader (S1, S7, D1, E4,
ADR-0005).

Every LinkedIn page read goes through :class:`BudgetedLinkedIn`, which

* pins the host to LinkedIn (or the configured testbed hosts),
* charges the member's **one shared LinkedIn action budget** through the policy
  layer before the read (one action per page load plus one per scroll, S1), so the
  kill switch and pauses stop it too (H7),
* adds normal pacing between actions (rate limiting, not evasion), and
* checks every page for account-health signals: on a warning, restriction or
  re-verification page it pauses every module that uses the LinkedIn account and
  raises :class:`~snoozehire.contracts.errors.AccountHealthWarning` (S7); it never
  tries to get around it.

Where the HTML comes from is a :class:`PageSource`:

* :class:`FixturePageSource`: saved pages (tests, offline demos);
* :class:`HttpPageSource`: plain HTTP, for the local testbed's LinkedIn-like pages;
* :class:`CdpPageSource`: the member's signed-in Chromium over CDP. **Live only**;
  gated behind an explicit ``enabled`` flag so no test or dry run can reach LinkedIn.
"""

from __future__ import annotations

import asyncio
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from pydantic import AwareDatetime, Field

from snoozehire.contracts._base import ContractModel, utc_now
from snoozehire.contracts.errors import AccountHealthWarning, ConfigError, SnoozeHireError
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PauseReason,
    PolicyDecision,
    PolicyService,
)

from ._types import Sleeper

__all__ = [
    "LINKEDIN_HOSTS",
    "LINKEDIN_MODULES",
    "ActionRefused",
    "BudgetedLinkedIn",
    "CdpPageSource",
    "CdpSettings",
    "FixturePageSource",
    "HealthSignal",
    "HttpPageSource",
    "LinkedInSignedOut",
    "Pacing",
    "PageSnapshot",
    "PageSource",
    "detect_account_health",
]

LINKEDIN_HOSTS: tuple[str, ...] = ("linkedin.com",)
"""Hosts (and their subdomains) a LinkedIn page read may target."""

LINKEDIN_MODULES: tuple[ModuleName, ...] = (
    ModuleName.APPLY,
    ModuleName.DISCOVERY,
    ModuleName.COLLECTOR,
    ModuleName.INBOX,
)
"""Every module that uses the member's LinkedIn account; all pause on a warning (S7)."""


class PageSnapshot(ContractModel):
    """One page as read: its final URL and HTML (untrusted, S3)."""

    url: str
    html: str
    status: int = 200
    fetched_at: AwareDatetime = Field(default_factory=utc_now)


@runtime_checkable
class PageSource(Protocol):
    """Reads one page, optionally scrolling to load more of it (lazy-loaded feeds)."""

    async def fetch(self, url: str, *, scrolls: int = 0) -> PageSnapshot:
        """Return the page at ``url`` after ``scrolls`` scroll steps."""
        ...


class HealthSignal(StrEnum):
    """What a LinkedIn page says about the account (S7)."""

    OK = "ok"
    WARNING = "warning"
    RESTRICTED = "restricted"
    VERIFICATION = "verification"
    SIGNED_OUT = "signed_out"


_RESTRICTED = re.compile(
    r"your account (?:has been|is) (?:temporarily )?restricted|account restricted|"
    r"we(?:'ve| have) restricted your account",
    re.IGNORECASE,
)
_WARNING = re.compile(
    r"unusual activity|suspicious activity|automated (?:activity|behaviou?r)|"
    r"we(?:'ve| have) noticed (?:some )?(?:unusual|suspicious)|"
    r"you(?:'ve| have) reached the (?:weekly|commercial use) (?:invitation |search )?limit|"
    r"commercial use limit",
    re.IGNORECASE,
)
_VERIFICATION = re.compile(
    r"let(?:'s| us) do a quick security check|security verification|verify (?:that )?it(?:'s| is) you|"
    r"confirm (?:that )?you(?:'re| are) (?:a )?(?:human|not a robot)|please verify your identity",
    re.IGNORECASE,
)
_SIGNED_OUT = re.compile(
    r"sign in to (?:linkedin|see|view)|join (?:linkedin|now) to see|"
    r"<form[^>]+(?:login-submit|/uas/login|/checkpoint/lg/login)",
    re.IGNORECASE,
)


def detect_account_health(snapshot: PageSnapshot) -> HealthSignal:
    """Classify a LinkedIn page: warning, restriction, re-verification, signed out, or ok."""
    path = urlsplit(snapshot.url).path.lower()
    html = snapshot.html
    if "/checkpoint/challenge" in path or "/checkpoint/rp" in path:
        return HealthSignal.VERIFICATION
    if "/login" in path or "/uas/login" in path or "/authwall" in path:
        return HealthSignal.SIGNED_OUT
    if _RESTRICTED.search(html):
        return HealthSignal.RESTRICTED
    if _VERIFICATION.search(html):
        return HealthSignal.VERIFICATION
    if _WARNING.search(html):
        return HealthSignal.WARNING
    if _SIGNED_OUT.search(html):
        return HealthSignal.SIGNED_OUT
    return HealthSignal.OK


class ActionRefused(SnoozeHireError):
    """The policy layer refused a LinkedIn action: budget used up, paused or killed (S1, H7)."""

    code = "linkedin_action_refused"

    def __init__(self, decision: PolicyDecision) -> None:
        refusal = decision.refusal.value if decision.refusal else "refused"
        super().__init__(f"{refusal}: {decision.detail}" if decision.detail else refusal)
        self.decision = decision


class LinkedInSignedOut(SnoozeHireError):
    """The LinkedIn session is signed out; the member must sign in again (TM4, ADR-0005)."""

    code = "linkedin_signed_out"


@dataclass(slots=True)
class Pacing:
    """Normal pacing between LinkedIn actions: a random wait in ``[min_s, max_s]``."""

    min_s: float = 4.0
    max_s: float = 9.0
    sleeper: Sleeper = asyncio.sleep
    rng: random.Random = field(default_factory=random.Random)

    async def wait(self) -> None:
        """Wait one pacing interval (nothing when both bounds are 0)."""
        if self.max_s <= 0:
            return
        await self.sleeper(self.rng.uniform(self.min_s, self.max_s))


def _host_allowed(url: str, allowed: Sequence[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith(f".{h}") for h in allowed)


class BudgetedLinkedIn:
    """The only way the collector and the inbox reader read LinkedIn pages (S1, S7)."""

    def __init__(
        self,
        source: PageSource,
        *,
        policy: PolicyService,
        member_id: str,
        module: ModuleName,
        pacing: Pacing | None = None,
        allowed_hosts: Sequence[str] = LINKEDIN_HOSTS,
    ) -> None:
        self._source = source
        self._policy = policy
        self._member = member_id
        self._module = module
        self._pacing = pacing or Pacing()
        self._allowed = tuple(h.lower() for h in allowed_hosts)
        self._first = True
        self.actions_used = 0
        self.pages_read = 0

    @property
    def member_id(self) -> str:
        """The member whose account and budget this reader uses."""
        return self._member

    async def fetch(self, url: str, *, scrolls: int = 0) -> PageSnapshot:
        """Charge, pace, read and health-check one page.

        Raises :class:`ActionRefused` when the policy refuses the charge,
        :class:`AccountHealthWarning` on a warning page (after pausing the LinkedIn
        modules) and :class:`LinkedInSignedOut` when the session is gone.
        """
        if not _host_allowed(url, self._allowed):
            msg = f"refusing to read {url!r}: host is not pinned for LinkedIn reads"
            raise ValueError(msg)
        actions = 1 + max(0, scrolls)
        decision = await self._policy.charge(
            self._member,
            self._module,
            [BudgetCharge(kind=BudgetKind.LINKEDIN_ACTIONS_PER_DAY, amount=float(actions))],
        )
        if not decision.allowed:
            raise ActionRefused(decision)
        if not self._first:
            await self._pacing.wait()
        self._first = False
        snapshot = await self._source.fetch(url, scrolls=scrolls)
        self.actions_used += actions
        self.pages_read += 1
        if not _host_allowed(snapshot.url, self._allowed):
            msg = f"LinkedIn read of {url!r} ended on an unpinned host"
            raise ValueError(msg)
        signal = detect_account_health(snapshot)
        if signal is HealthSignal.SIGNED_OUT:
            msg = "the LinkedIn session is signed out; sign in again from the console"
            raise LinkedInSignedOut(msg)
        if signal is not HealthSignal.OK:
            detail = f"{signal.value} page at {urlsplit(snapshot.url).path}"
            for module in LINKEDIN_MODULES:
                await self._policy.pause(self._member, module, PauseReason.LINKEDIN_WARNING, detail)
            raise AccountHealthWarning("linkedin", detail)
        return snapshot


# --------------------------------------------------------------------------- sources


class FixturePageSource:
    """Saved pages keyed by full URL or by URL path (offline, X4)."""

    def __init__(self, pages: Mapping[str, str], *, default: str | None = None) -> None:
        self._pages = dict(pages)
        self._default = default
        self.requests: list[tuple[str, int]] = []

    async def fetch(self, url: str, *, scrolls: int = 0) -> PageSnapshot:
        """Return the fixture for ``url`` (exact match, then path match, then default)."""
        self.requests.append((url, scrolls))
        html = self._pages.get(url)
        if html is None:
            html = self._pages.get(urlsplit(url).path)
        if html is None:
            html = self._default
        if html is None:
            return PageSnapshot(url=url, html="<html><body></body></html>", status=404)
        return PageSnapshot(url=url, html=html)


class HttpPageSource:
    """Plain HTTP reads for the local testbed's LinkedIn-like pages (no scrolling)."""

    def __init__(self, *, client: httpx.AsyncClient | None = None, timeout_s: float = 30.0) -> None:
        self._client = client or httpx.AsyncClient(timeout=timeout_s, follow_redirects=True)

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()

    async def fetch(self, url: str, *, scrolls: int = 0) -> PageSnapshot:
        """GET ``url``; the testbed paginates instead of lazy-loading, so scrolls are unused."""
        del scrolls
        response = await self._client.get(url)
        return PageSnapshot(url=str(response.url), html=response.text, status=response.status_code)


@dataclass(frozen=True, slots=True)
class CdpSettings:
    """Settings of the live CDP reader. ``enabled`` must be set explicitly."""

    cdp_url: str
    enabled: bool = False
    scroll_pixels: int = 1400
    settle_ms: int = 1500
    navigation_timeout_ms: int = 45_000


class CdpPageSource:
    """Reads pages in the member's own signed-in Chromium over CDP (ADR-0005).

    **Live only.** It drives a real browser on a real LinkedIn session, so it refuses to
    start unless :attr:`CdpSettings.enabled` is True (the integrator sets it from the
    member's config); tests use :class:`FixturePageSource` or :class:`HttpPageSource`.
    It only navigates, scrolls and reads HTML: no clicks, no typing, no scripts.
    """

    def __init__(self, settings: CdpSettings) -> None:
        if not settings.enabled:
            msg = "the live LinkedIn reader is disabled; enable it explicitly in the config"
            raise ConfigError(msg, ["collector live CDP reader not enabled"])
        self._settings = settings

    async def fetch(self, url: str, *, scrolls: int = 0) -> PageSnapshot:  # pragma: no cover - live
        """Open ``url`` in a new tab of the existing context, scroll, read, close the tab."""
        from playwright.async_api import async_playwright

        settings = self._settings
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(settings.cdp_url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()
            try:
                response = await page.goto(
                    url, wait_until="domcontentloaded", timeout=settings.navigation_timeout_ms
                )
                await page.wait_for_timeout(settings.settle_ms)
                for _ in range(max(0, scrolls)):
                    await page.mouse.wheel(0, settings.scroll_pixels)
                    await page.wait_for_timeout(settings.settle_ms)
                html = await page.content()
                status = response.status if response is not None else 200
                return PageSnapshot(url=page.url, html=html, status=status)
            finally:
                await page.close()
