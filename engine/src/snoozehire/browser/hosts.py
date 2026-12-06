"""Domain pinning (ADR-0005 decision 4, S3, ADR-0007 control 4).

Navigation and typing are pinned to the job's domains: the hosts the spine allowed for
the job, the apply URL's host and the known ATS hosts. A pin entry matches the host
itself and its subdomains (``greenhouse.io`` pins ``boards.greenhouse.io``).

When live sites are disabled (the default), only loopback hosts are reachable at all, so
tests and development checkouts never touch real portals (BUILD_BRIEF rule 2).

**Tenants.** Most ATS hosts serve many companies: ``jobs.lever.co/<company>/...``,
``boards.greenhouse.io/<company>/...``, ``<company>.wd5.myworkdayjobs.com``. A host pin
alone would let a link in untrusted JD or post text lead to another (possibly an
attacker's) tenant on the same host. :func:`tenant_of` names the tenant of a URL; the
session takes the tenant from the job's apply URL and refuses to type, upload or submit
on any other tenant of that ATS.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from snoozehire.contracts.errors import DomainNotAllowed
from snoozehire.contracts.jobs import PortalKind
from snoozehire.mail.domains import registrable_domain
from snoozehire.mail.otp import SHARED_HOST_DOMAINS, otp_sender_name

__all__ = [
    "JOB_PLATFORM_DOMAINS",
    "KNOWN_ATS_HOSTS",
    "PATH_TENANT_HOSTS",
    "SHORT_LINK_TARGETS",
    "HostPin",
    "LiveSitesDisabled",
    "Tenant",
    "employer_domain",
    "host_matches",
    "host_of",
    "is_loopback_host",
    "named_for",
    "on_job_platform",
    "owner_name",
    "path_pins_for_job",
    "pins_for_job",
    "same_owner",
    "tenant_of",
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

PATH_TENANT_HOSTS: dict[str, str] = {
    "jobs.lever.co": "lever",
    "jobs.eu.lever.co": "lever",
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "boards.eu.greenhouse.io": "greenhouse",
    "job-boards.eu.greenhouse.io": "greenhouse",
    "jobs.ashbyhq.com": "ashby",
    "jobs.smartrecruiters.com": "smartrecruiters",
    "careers.smartrecruiters.com": "smartrecruiters",
    "apply.workable.com": "workable",
}
"""Multi-tenant ATS hosts whose first path segment names the company (host -> family)."""

_SUBDOMAIN_TENANTS: dict[str, str] = {
    "myworkdayjobs.com": "workday",
    "icims.com": "icims",
    "taleo.net": "taleo",
    "workable.com": "workable",
}
"""Multi-tenant ATS domains whose first host label names the company (suffix -> family)."""

JOB_PLATFORM_DOMAINS: tuple[str, ...] = (
    "sapsf.com",
    "sapsf.eu",
    "successfactors.com",
    "successfactors.eu",
    "oraclecloud.com",
    "taleo.net",
    "myworkdayjobs.com",
    "myworkday.com",
    "myworkdaysite.com",
    "icims.com",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "workable.com",
    "jobvite.com",
    "avature.net",
    "brassring.com",
    "phenompeople.com",
    "eightfold.ai",
    "darwinbox.in",
    "darwinbox.com",
    "zohorecruit.com",
    "zohorecruit.in",
    "freshteam.com",
    "turbohire.co",
    "bamboohr.com",
    "recruitee.com",
    "teamtailor.com",
    "breezy.hr",
    "personio.de",
    "personio.com",
    "keka.com",
    "pinpointhq.com",
    "comeet.com",
    "applytojob.com",
    "dayforcehcm.com",
    "csod.com",
    "ultipro.com",
    "mynexthire.com",
    "mynexthire.io",
)
"""Hiring platforms that host many employers' application sites, one tenant host each
(``career2.sapsf.com``, ``acme.taleo.net``). An employer's apply flow moving to one of
them is ordinary; approve-once keeps the exact tenant host, never the whole platform
(see :func:`on_job_platform`)."""

_NOT_A_TENANT = frozenset({"", "api", "embed", "j", "oneclick-ui", "static", "assets"})
_GENERIC_LABELS = frozenset({"www", "apply", "jobs", "careers"})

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


@dataclass(frozen=True, slots=True)
class Tenant:
    """One company's space on a multi-tenant ATS (``lever`` / ``acme``)."""

    family: str
    name: str


def _segments(path: str) -> list[str]:
    return [unquote(p).strip().lower() for p in path.split("/") if p.strip()]


def tenant_of(url: str, extra_path_hosts: Mapping[str, str] | None = None) -> Tenant | None:
    """The ATS tenant of ``url``, or None when the host is not a known multi-tenant ATS
    (or the URL does not name a tenant, like an API call).

    ``extra_path_hosts`` adds hosts whose first path segment names the tenant (host ->
    family), for portals not listed in :data:`PATH_TENANT_HOSTS`.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").strip(".").lower()
    if not host:
        return None
    segments = _segments(parts.path)
    path_hosts = {
        **PATH_TENANT_HOSTS,
        **{k.lower(): v for k, v in (extra_path_hosts or {}).items()},
    }
    family = path_hosts.get(host)
    if family is not None:
        if family == "greenhouse" and segments[:1] == ["embed"]:
            names = parse_qs(parts.query).get("for") or [""]
            return Tenant(family, names[0].lower()) if names[0] else None
        if family == "smartrecruiters" and segments[:2] == ["oneclick-ui", "company"]:
            return Tenant(family, segments[2]) if len(segments) > 2 else None
        first = segments[0] if segments else ""
        return None if first in _NOT_A_TENANT else Tenant(family, first)
    if host.endswith(".myworkday.com"):  # wd5.myworkday.com/<tenant>/...
        return Tenant("workday", segments[0]) if segments else None
    if host.endswith(".myworkdaysite.com"):  # wd3.myworkdaysite.com/recruiting/<tenant>/...
        if "recruiting" in segments:
            index = segments.index("recruiting") + 1
            return Tenant("workday", segments[index]) if index < len(segments) else None
        return None
    for suffix, family in _SUBDOMAIN_TENANTS.items():
        if host.endswith("." + suffix):
            label = host[: -len(suffix) - 1].split(".")[0]
            return None if label in _GENERIC_LABELS else Tenant(family, label)
    return None


def _normalise_pin(entry: str) -> str:
    entry = entry.strip().lower()
    return host_of(entry if "://" in entry else f"http://{entry}")


def employer_domain(apply_host: str) -> str | None:
    """The apply host's registrable domain when that whole domain is the employer's own
    (``www.example.jobs`` -> ``example.jobs``, so its sign-in at ``passport.example.jobs``
    is reachable). None for a multi-tenant ATS domain (each company is one tenant there;
    :func:`tenant_of` scopes those) and for a platform that hosts anyone's pages
    (``docs.google.com``, ``someone.github.io``): there the exact host stays the pin.
    The same rule scopes OTP senders (:func:`snoozehire.mail.otp.otp_sender_domains`)."""
    domain = registrable_domain(apply_host)
    if domain is None or domain in SHARED_HOST_DOMAINS:
        return None
    ats_domains = [h for hosts in KNOWN_ATS_HOSTS.values() for h in hosts]
    ats_domains += [*PATH_TENANT_HOSTS, *_SUBDOMAIN_TENANTS]
    if any(host_matches(domain, d) or host_matches(d, domain) for d in ats_domains):
        return None
    return domain


def on_job_platform(host: str) -> bool:
    """True for one employer's tenant host on a hiring platform (``acme.taleo.net``,
    ``career2.sapsf.com``): a subdomain of :data:`JOB_PLATFORM_DOMAINS`, never the
    platform's own bare domain or ``www``."""
    host = host.strip().strip(".").lower()
    for domain in JOB_PLATFORM_DOMAINS:
        if host.endswith("." + domain):
            tenant = host[: -len(domain) - 1]
            return bool(tenant) and tenant != "www"
    return False


def named_for(host: str, company: str | None) -> bool:
    """True when ``host``'s registrable domain carries the employer's compact name
    (:func:`~snoozehire.mail.otp.otp_sender_name`) as its name (``www.rubrik.com`` for
    Rubrik) or as its brand TLD (``bwelcome.hr.bnpparibas`` for BNP Paribas: only the
    brand registers names under its own TLD). Never a shared host or a tenant on a
    private suffix (``rubrik.github.io`` is anyone's)."""
    name = otp_sender_name(company)
    domain = registrable_domain(host) if host else None
    if name is None or domain is None or domain in SHARED_HOST_DOMAINS:
        return False
    if domain != registrable_domain(host, icann_only=True):
        return False
    label, suffix = domain.split(".", 1)
    return name in {label.replace("-", ""), suffix}


def owner_name(host: str, apply_host: str, company: str | None = None) -> str | None:
    """The name ``host``'s registrable domain shares with the employer's own domain:
    the same name (``example`` for ``example.dev`` and ``www.example.jobs``) or, both
    under the employer's brand TLD, that TLD (``bnpparibas`` for ``hr.bnpparibas`` and
    ``group.bnpparibas`` of BNP Paribas, see :func:`named_for`). None without an
    employer domain or a shared name."""
    site = employer_domain(apply_host) if apply_host else None
    domain = registrable_domain(host) if host else None
    if site is None or domain is None:
        return None
    label, suffix = domain.split(".", 1)
    site_label, site_suffix = site.split(".", 1)
    if label == site_label:
        return label
    if suffix == site_suffix and "." not in suffix and named_for(host, company):
        return suffix  # a brand TLD: its name is the employer's (seen live: BNP Paribas)
    return None


def same_owner(host: str, apply_host: str, company: str | None = None) -> bool:
    """True when ``host``'s domain and the employer's own share a name (:func:`owner_name`);
    False without an employer domain."""
    return owner_name(host, apply_host, company) is not None


SHORT_LINK_TARGETS: dict[str, tuple[tuple[str, str], ...]] = {
    "forms.gle": (("docs.google.com", "/forms/"),),
}
"""Short-link hosts whose links always lead to one path of a shared platform host
(apply host -> (host, path prefix) pairs). Seen live: a ``forms.gle`` apply link moves
to ``docs.google.com/forms/...`` and the run was left on a blank page. Pinning the
whole of ``docs.google.com`` would open every Google document to the run, so only the
forms path is pinned (exact host, see :meth:`HostPin.allows_url`)."""


def path_pins_for_job(apply_url: str) -> tuple[tuple[str, str], ...]:
    """The (host, path prefix) pins a job's apply link needs besides its hosts: only a
    short link of :data:`SHORT_LINK_TARGETS` has any."""
    return SHORT_LINK_TARGETS.get(host_of(apply_url), ())


def _path_of(url: str) -> str | None:
    """The URL's path, or None when it has a dot segment (raw or percent-encoded) that
    could climb out of a pinned prefix."""
    try:
        path = urlsplit(url.strip()).path or "/"
    except ValueError:
        return None
    if any(unquote(s) in {".", ".."} for s in path.split("/")):
        return None
    return path


def pins_for_job(
    *,
    apply_url: str,
    allowed_hosts: Iterable[str],
    portal: PortalKind,
    pin_all_known: bool = False,
    extra_known: Mapping[str, Iterable[str]] | None = None,
) -> frozenset[str]:
    """Return the pinned host set for one job (ADR-0005): the allowed hosts, the apply
    host (widened to the employer's own domain, see :func:`employer_domain`) and the
    known hosts of the job's own portal. ``pin_all_known`` also pins every other
    portal's hosts (off by default: they are multi-tenant, so any company's, or an
    attacker's, tenant would be reachable)."""
    pins = {_normalise_pin(h) for h in allowed_hosts}
    apply_host = host_of(apply_url)
    if apply_host:
        pins.add(apply_host)
        employer = employer_domain(apply_host)
        if employer is not None:
            pins.add(employer)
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
    paths: tuple[tuple[str, str], ...] = ()
    """(host, path prefix) pins: only URLs on exactly that host under that path (see
    :func:`path_pins_for_job`). ``allows_host`` never counts them: a bare host says
    nothing about the path."""

    def reachable(self, host: str) -> bool:
        """True when ``host`` may be contacted at all (live switch)."""
        return self.live or is_loopback_host(host)

    def allows_host(self, host: str) -> bool:
        """True when ``host`` is pinned and reachable."""
        return self.reachable(host) and any(host_matches(host, pin) for pin in self.pins)

    def _path_pinned(self, url: str) -> bool:
        """True when ``url`` is under one of the (host, path prefix) pins."""
        if not self.paths:
            return False
        host = host_of(url)
        path = _path_of(url)
        return path is not None and any(
            host == pin_host and path.startswith(prefix) for pin_host, prefix in self.paths
        )

    def _allows_page(self, url: str) -> bool:
        host = host_of(url)
        return self.allows_host(host) or (self.reachable(host) and self._path_pinned(url))

    def _pinned_but_unreachable(self, host: str, url: str) -> bool:
        pinned = any(host_matches(host, p) for p in self.pins) or self._path_pinned(url)
        return bool(host) and not self.reachable(host) and pinned

    def allows_url(self, url: str) -> bool:
        """True when a top-level navigation to ``url`` is allowed."""
        scheme = urlsplit(url).scheme.lower() if url else ""
        if scheme in _ALWAYS_OK_SCHEMES:
            return True
        if scheme not in _NAVIGABLE_SCHEMES:
            return False
        return self._allows_page(url)

    def check_navigation(self, url: str) -> None:
        """Raise :class:`DomainNotAllowed` unless navigating to ``url`` is allowed."""
        if self.allows_url(url):
            return
        host = host_of(url) or url[:64]
        if self._pinned_but_unreachable(host, url):
            raise LiveSitesDisabled(host)
        raise DomainNotAllowed(host)

    def check_typing(self, url: str) -> None:
        """Raise :class:`DomainNotAllowed` (typing) unless the page at ``url`` is pinned."""
        scheme = urlsplit(url).scheme.lower() if url else ""
        if scheme in _NAVIGABLE_SCHEMES and self._allows_page(url):
            return
        host = host_of(url) or url[:64]
        if self._pinned_but_unreachable(host, url):
            raise LiveSitesDisabled(host, typing=True)
        raise DomainNotAllowed(host, typing=True)
