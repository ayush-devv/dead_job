"""Helpers that turn source data into clean :class:`JobPosting` fields (X1, X8, BF16).

* :func:`detect_portal` names the ATS behind an apply URL (B1).
* :func:`unwrap_redirect` keeps the **direct** apply URL behind LinkedIn's redirect
  wrappers (BF16).
* :func:`platform_keys` gives source-independent job keys ("linkedin:4012345678",
  "greenhouse:123") so the same job found through two channels dedups (X8).
* :func:`html_to_text` reduces untrusted HTML to plain text (S3): scripts, styles and
  markup are dropped, nothing is ever executed.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from snoozehire.contracts.jobs import JobPosting, PortalKind

__all__ = [
    "LINKEDIN_JOB_ID",
    "canonical_url",
    "detect_portal",
    "host_matches",
    "host_of",
    "html_to_text",
    "parse_relative_age",
    "platform_keys",
    "platform_keys_for_url",
    "to_aware_datetime",
    "unwrap_redirect",
]

LINKEDIN_JOB_ID = "linkedin_job_id"
"""``JobPosting.extras`` key with the LinkedIn job ID, whatever channel found it."""

_PORTAL_HOSTS: tuple[tuple[str, PortalKind], ...] = (
    ("linkedin.com", PortalKind.LINKEDIN),
    ("myworkdayjobs.com", PortalKind.WORKDAY),
    ("myworkdaysite.com", PortalKind.WORKDAY),
    ("workday.com", PortalKind.WORKDAY),
    ("greenhouse.io", PortalKind.GREENHOUSE),
    ("lever.co", PortalKind.LEVER),
    ("ashbyhq.com", PortalKind.ASHBY),
    ("icims.com", PortalKind.ICIMS),
    ("smartrecruiters.com", PortalKind.SMARTRECRUITERS),
    ("taleo.net", PortalKind.TALEO),
    ("workable.com", PortalKind.WORKABLE),
    ("naukri.com", PortalKind.NAUKRI),
)

_TRACKING_PARAMS = frozenset(
    {
        "trackingid",
        "refid",
        "trk",
        "trkinfo",
        "lipi",
        "midtoken",
        "midsig",
        "eid",
        "otptoken",
        "ref",
        "referer",
        "referrer",
        "src",
        "source",
        "gclid",
        "fbclid",
        "position",
        "pagenum",
        "from",
        "alertaction",
        "savedsearchid",
    }
)


def host_of(url: str | None) -> str:
    """Lower-case host of ``url`` without ``www.`` and port; empty when unparseable."""
    if not url:
        return ""
    try:
        host = urlsplit(url.strip()).hostname or ""
    except ValueError:
        return ""
    return host.lower().removeprefix("www.")


def host_matches(host: str, domain: str) -> bool:
    """True when ``host`` is ``domain`` or one of its subdomains."""
    host, domain = host.lower(), domain.lower().removeprefix("www.")
    return host == domain or host.endswith("." + domain)


def detect_portal(url: str | None) -> PortalKind:
    """The application portal behind ``url`` by its host (B1)."""
    host = host_of(url)
    for domain, portal in _PORTAL_HOSTS:
        if host_matches(host, domain):
            return portal
    return PortalKind.UNKNOWN


def unwrap_redirect(url: str) -> str:
    """Return the destination of a LinkedIn redirect wrapper, else ``url`` unchanged.

    LinkedIn wraps external apply links (``/jobs/view/externalApply/<id>?url=...`` and
    ``/redir/redirect?url=...``); BF16 keeps the direct URL.
    """
    host = host_of(url)
    if not host_matches(host, "linkedin.com"):
        return url
    query = parse_qs(urlsplit(url).query)
    for key in ("url", "dest", "destination"):
        values = query.get(key)
        if values and values[0].startswith(("http://", "https://")):
            return unquote(values[0])
    return url


def canonical_url(url: str) -> str:
    """``url`` without tracking parameters and fragment, host lower-cased."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


_LINKEDIN_VIEW = re.compile(r"/jobs/view/(?:[^/?#]*?-)?(\d{6,})")
_LINKEDIN_PARAM = re.compile(r"(?:currentJobId|jobId)=(\d{6,})")
_GREENHOUSE = re.compile(r"/jobs/(\d{4,})")
_GH_JID = re.compile(r"gh_jid=(\d{4,})")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_LEVER = re.compile(rf"lever\.co/[^/]+/({_UUID})", re.IGNORECASE)
_ASHBY = re.compile(rf"ashbyhq\.com/[^/]+/({_UUID})", re.IGNORECASE)
_NAUKRI = re.compile(r"naukri\.com/job-listings-[^?#]*?-(\d{9,})")
_INDEED = re.compile(r"[?&]jk=([0-9a-f]{8,})", re.IGNORECASE)
_WORKDAY = re.compile(r"/job/[^?#]*_([A-Za-z0-9-]+)(?:[/?#]|$)")


def platform_keys_for_url(url: str | None) -> frozenset[str]:
    """Source-independent job keys found in one URL (X8)."""
    if not url:
        return frozenset()
    url = unwrap_redirect(url)
    host = host_of(url)
    keys: set[str] = set()
    if host_matches(host, "linkedin.com"):
        for pattern in (_LINKEDIN_VIEW, _LINKEDIN_PARAM):
            match = pattern.search(url)
            if match:
                keys.add(f"linkedin:{match.group(1)}")
    if host_matches(host, "greenhouse.io"):
        match = _GREENHOUSE.search(url)
        if match:
            keys.add(f"greenhouse:{match.group(1)}")
    match = _GH_JID.search(url)
    if match:
        keys.add(f"greenhouse:{match.group(1)}")
    for pattern, name in ((_LEVER, "lever"), (_ASHBY, "ashby")):
        match = pattern.search(url)
        if match:
            keys.add(f"{name}:{match.group(1).lower()}")
    match = _NAUKRI.search(url)
    if match:
        keys.add(f"naukri:{match.group(1)}")
    if host_matches(host, "indeed.com") or ".indeed." in f".{host}":
        match = _INDEED.search(url)
        if match:
            keys.add(f"indeed:{match.group(1).lower()}")
    if detect_portal(url) is PortalKind.WORKDAY:
        match = _WORKDAY.search(urlsplit(url).path)
        if match:
            keys.add(f"workday:{host}:{match.group(1).lower()}")
    return frozenset(keys)


def platform_keys(posting: JobPosting) -> frozenset[str]:
    """Every source-independent key of a posting (X8): from its source URLs, its apply
    URL and the ``linkedin_job_id`` extra."""
    keys: set[str] = set()
    for ref in posting.source_refs:
        keys.update(platform_keys_for_url(ref.url))
    keys.update(platform_keys_for_url(posting.apply_route.url))
    linkedin_id = posting.extras.get(LINKEDIN_JOB_ID)
    if linkedin_id:
        keys.add(f"linkedin:{linkedin_id.strip()}")
    return frozenset(keys)


def html_to_text(html: str) -> str:
    """Plain text of untrusted HTML (S3): scripts and styles removed, blocks on new lines."""
    if not html.strip():
        return ""
    if "<" not in html:
        return _tidy(html)
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "template", "iframe", "svg"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    return _tidy(soup.get_text("\n"))


def _tidy(text: str) -> str:
    lines = (re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


_AGE = re.compile(
    r"(?P<n>\d+)\+?\s*(?P<unit>minute|min|hour|hr|day|week|wk|month|mo|year|yr)s?\s+ago",
    re.IGNORECASE,
)
_UNIT_DAYS = {
    "minute": 1 / 1440,
    "min": 1 / 1440,
    "hour": 1 / 24,
    "hr": 1 / 24,
    "day": 1,
    "week": 7,
    "wk": 7,
    "month": 30,
    "mo": 30,
    "year": 365,
    "yr": 365,
}


def parse_relative_age(text: str, now: datetime) -> datetime | None:
    """Turn "3 days ago", "2 weeks ago", "30+ days ago", "Just now" into a datetime."""
    lowered = text.lower()
    if re.search(r"\b(?:just now|today|moments? ago)\b", lowered):
        return now
    if "yesterday" in lowered:
        return now - timedelta(days=1)
    match = _AGE.search(lowered)
    if not match:
        return None
    days = int(match.group("n")) * _UNIT_DAYS[match.group("unit").lower()]
    return now - timedelta(days=days)


def to_aware_datetime(value: object) -> datetime | None:
    """A timezone-aware datetime from a datetime, date, ISO string or epoch milliseconds."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, int | float) and not isinstance(value, bool):
        seconds = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(seconds, tz=UTC)
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None
