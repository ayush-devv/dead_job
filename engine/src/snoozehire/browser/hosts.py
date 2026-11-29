"""Domain pinning (ADR-0005 decision 4, S3, ADR-0007 control 4).

Navigation and typing are pinned to the job's domains: the hosts the spine allowed for
the job, the apply URL's host and the known ATS hosts. A pin entry matches the host
itself and its subdomains (``greenhouse.io`` pins ``boards.greenhouse.io``).

When live sites are disabled (the default), only loopback hosts are reachable at all, so
tests and development checkouts never touch real portals (BUILD_BRIEF rule 2).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from snoozehire.contracts.errors import DomainNotAllowed
from snoozehire.contracts.jobs import PortalKind

__all__ = [
    "KNOWN_ATS_HOSTS",
    "HostPin",
    "LiveSitesDisabled",
    "host_matches",
    "host_of",
    "is_loopback_host",
    "pins_for_job",
]

KNOWN_ATS_HOSTS: dict[PortalKind, tuple[str, ...]] = {
    PortalKind.LINKEDIN: ("linkedin.com",),
    PortalKind.GREENHOUSE: ("greenhouse.io", "grnh.se"),
    PortalKind.LEVER: ("lever.co",),
    PortalKind.WORKDAY: ("myworkdayjobs.com", "myworkday.com", "myworkdaysite.com"),
    PortalKind.ASHBY: ("ashbyhq.com",),
    PortalKind.ICIMS: ("icims.com",),
    PortalKind.SMARTRECRUITERS: ("smartrecruiters.com",),
    PortalKind.TALEO: ("taleo.net",),
    PortalKind.WORKABLE: ("workable.com",),
    PortalKind.NAUKRI: ("naukri.com",),
}
"""Known ATS hosts per portal (ADR-0005). LinkedIn is only pinned for LinkedIn jobs."""

_ALWAYS_OK_SCHEMES = frozenset({"about"})
_NAVIGABLE_SCHEMES = frozenset({"http", "https"})
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


class LiveSitesDisabled(DomainNotAllowed):
    """A real (non-loopback) host was requested while ``BrowserSettings.live`` is off."""

    code = "live_sites_disabled"

    def __init__(self, host: str, *, typing: bool = False) -> None:
        super().__init__(host, typing=typing)
        self.message = f"host {host!r} is not reachable: live sites are disabled (browser.live)"
        self.args = (self.message,)


def host_of(url: str) -> str:
    """Return the lower-case host of ``url`` without port or brackets ('' when none)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    return (parts.hostname or "").strip(".").lower()


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` names and loopback IP addresses."""
    name = host.strip().strip("[]").lower()
    if name in _LOOPBACK_NAMES or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def host_matches(host: str, pin: str) -> bool:
    """True when ``host`` equals ``pin`` or is a subdomain of it (IPs match exactly)."""
    host = host.strip(".").lower()
    pin = pin.strip(".").lower()
    if not host or not pin:
        return False
    if host == pin:
        return True
    if _is_ip(host) or _is_ip(pin):
        return False
    return host.endswith("." + pin)


def _normalise_pin(entry: str) -> str:
    entry = entry.strip().lower()
    return host_of(entry if "://" in entry else f"http://{entry}")


def pins_for_job(
    *,
    apply_url: str,
    allowed_hosts: Iterable[str],
    portal: PortalKind,
    pin_all_known: bool = True,
    extra_known: Mapping[str, Iterable[str]] | None = None,
) -> frozenset[str]:
    """Return the pinned host set for one job (ADR-0005: apply host + known ATS hosts)."""
    pins = {_normalise_pin(h) for h in allowed_hosts}
    apply_host = host_of(apply_url)
    if apply_host:
        pins.add(apply_host)
    kinds: set[PortalKind] = {portal}
    if pin_all_known:
        kinds |= {k for k in KNOWN_ATS_HOSTS if k is not PortalKind.LINKEDIN}
    for kind in kinds:
        pins.update(KNOWN_ATS_HOSTS.get(kind, ()))
        if extra_known:
            pins.update(_normalise_pin(h) for h in extra_known.get(kind.value, ()))
    return frozenset(p for p in pins if p)


@dataclass(frozen=True, slots=True)
class HostPin:
    """The pinned hosts of one session plus the live-sites switch."""

    pins: frozenset[str]
    live: bool = False

    def reachable(self, host: str) -> bool:
        """True when ``host`` may be contacted at all (live switch)."""
        return self.live or is_loopback_host(host)

    def allows_host(self, host: str) -> bool:
        """True when ``host`` is pinned and reachable."""
        return self.reachable(host) and any(host_matches(host, pin) for pin in self.pins)

    def allows_url(self, url: str) -> bool:
        """True when a top-level navigation to ``url`` is allowed."""
        scheme = urlsplit(url).scheme.lower() if url else ""
        if scheme in _ALWAYS_OK_SCHEMES:
            return True
        if scheme not in _NAVIGABLE_SCHEMES:
            return False
        return self.allows_host(host_of(url))

    def check_navigation(self, url: str) -> None:
        """Raise :class:`DomainNotAllowed` unless navigating to ``url`` is allowed."""
        if self.allows_url(url):
            return
        host = host_of(url) or url[:64]
        if host and not self.reachable(host) and any(host_matches(host, p) for p in self.pins):
            raise LiveSitesDisabled(host)
        raise DomainNotAllowed(host)

    def check_typing(self, url: str) -> None:
        """Raise :class:`DomainNotAllowed` (typing) unless the page at ``url`` is pinned."""
        scheme = urlsplit(url).scheme.lower() if url else ""
        if scheme in _NAVIGABLE_SCHEMES and self.allows_host(host_of(url)):
            return
        host = host_of(url) or url[:64]
        if host and not self.reachable(host) and any(host_matches(host, p) for p in self.pins):
            raise LiveSitesDisabled(host, typing=True)
        raise DomainNotAllowed(host, typing=True)
