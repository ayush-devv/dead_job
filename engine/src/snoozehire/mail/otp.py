"""OTP and verification-link extraction by rules (B4, BF4, SEC1).

The engine extracts the code itself; no model ever sees the email (ADR-0006). Codes are
taken only near an OTP phrase, and links only when their host is one of the request's
sender domains (or a subdomain), so a scoped fetch can never widen to arbitrary links.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from snoozehire.contracts.connectors import MailMessage
from snoozehire.contracts.jobs import PortalKind, normalize_company

from .domains import registrable_domain
from .parse import domain_matches, html_to_text

__all__ = [
    "DEFAULT_READ_SCHEDULE",
    "OTP_PHRASES",
    "PORTAL_OTP_SENDERS",
    "SHARED_HOST_DOMAINS",
    "OtpReadSchedule",
    "extract_code",
    "extract_link",
    "has_verification_link",
    "is_account_alert_text",
    "looks_like_account_alert",
    "looks_like_otp_mail",
    "otp_sender_domains",
    "otp_sender_name",
    "readable_snippet",
    "redact_codes",
    "scrub_text",
    "sender_named",
]

OTP_PHRASES = re.compile(
    r"verification code|one[- ]time (?:pass ?code|password|code)|security code|"
    r"\bpass ?code\b|\botp\b|confirmation code|login code|sign[- ]in code|access code|"
    r"your code is|code below|enter (?:this|the following) code|authentication code|"
    r"\b\d[- ]?digit (?:\w+ )?(?:code|pin)\b",
    re.IGNORECASE,
)
"""Phrases that mark an email (or a line) as carrying an OTP."""

_EDGE_BEFORE = r"(?<![\w/.\-])"
_EDGE_AFTER = r"(?![\w/\-]|[.:]\w)"
_CODE = re.compile(_EDGE_BEFORE + r"(\d{3}[- ]\d{3}|[A-Z0-9]{4,8})" + _EDGE_AFTER)
_YEAR = re.compile(r"^(19|20)\d{2}$")
_LINK = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_LINK_HINT = re.compile(
    r"verif|confirm|activat|validate|magic|sign[-_]?in|login|token|otp", re.IGNORECASE
)
_LOOKAHEAD_CHARS = 160


@dataclass(frozen=True, slots=True)
class OtpReadSchedule:
    """When the (at most two) reads happen, in seconds after the request (BF4, sizing §6).

    Tests and the testbed pass ``(0, 0)`` so nothing waits.
    """

    offsets: tuple[float, ...] = (20.0, 60.0)

    def __post_init__(self) -> None:
        if not self.offsets or len(self.offsets) > 2:
            msg = "an OTP read schedule has one or two reads (BF4)"
            raise ValueError(msg)
        if any(b < a for a, b in zip(self.offsets, self.offsets[1:], strict=False)):
            msg = "read offsets must not decrease"
            raise ValueError(msg)


DEFAULT_READ_SCHEDULE = OtpReadSchedule()


PORTAL_OTP_SENDERS: dict[PortalKind, tuple[str, ...]] = {
    PortalKind.WORKDAY: ("myworkday.com", "workday.com"),
    PortalKind.GREENHOUSE: ("greenhouse-mail.io", "greenhouse.io"),
    PortalKind.LEVER: ("hire.lever.co", "lever.co"),
    PortalKind.ASHBY: ("ashbyhq.com",),
    PortalKind.SMARTRECRUITERS: ("smartrecruiters.com",),
    PortalKind.ICIMS: ("icims.com",),
    PortalKind.TALEO: ("taleo.net",),
    PortalKind.WORKABLE: ("workablemail.com", "workable.com"),
    PortalKind.LINKEDIN: ("linkedin.com",),
    PortalKind.NAUKRI: ("naukri.com",),
    PortalKind.TESTBED: ("acme-careers.test",),
}
"""Known OTP sender domains per portal. Mail and link domains are both listed, because
links are only accepted on these domains."""


SHARED_HOST_DOMAINS: frozenset[str] = frozenset(
    {
        "google.com",
        "microsoft.com",
        "office.com",
        "live.com",
        "outlook.com",
        "apple.com",
        "amazon.com",
        "facebook.com",
        "zoho.com",
        "typeform.com",
        "jotform.com",
        "notion.so",
        "airtable.com",
        # Sign-in services every customer shares, one tenant per subdomain: widening
        # acme.okta.com to okta.com would reach every company's tenant (ADR-0005).
        "okta.com",
        "oktapreview.com",
        "okta-emea.com",
        "okta-gov.com",
        "auth0.com",
        "b2clogin.com",
        "microsoftonline.com",
        "onelogin.com",
        "jumpcloud.com",
        "pingone.com",
        "pingone.eu",
        "pingidentity.com",
        "duosecurity.com",
        "amazoncognito.com",
        "fusionauth.io",
        "frontegg.com",
        "stytch.com",
        "descope.com",
        "forgerock.io",
        "miniorange.com",
        "cyberark.cloud",
        # Platforms whose customers' sites and portals are subdomains.
        "force.com",
        "site.com",
        "salesforce.com",
        "salesforce-sites.com",
        "service-now.com",
        "servicenowservices.com",
        "sharepoint.com",
        "zendesk.com",
        "freshdesk.com",
        "hs-sites.com",
        "wixsite.com",
        "squarespace.com",
        "wordpress.com",
    }
)
"""Registrable domains that host anyone's pages (forms, sites, documents) or anyone's
sign-in (identity services), and send their own codes. An apply page on
``docs.google.com`` says nothing about the employer, so the scope stays the exact apply
host instead of widening to every ``*.google.com`` sender (whose codes are real Google
codes, B4). The same rule keeps the browser's pin and approve-once at the exact host
(``acme.okta.com``, never ``okta.com``)."""


TENANT_HOST_DOMAINS: frozenset[str] = frozenset({"myworkdayjobs.com", "myworkdaysite.com"})
"""ATS domains with one host per company tenant (``acme.wd5.myworkdayjobs.com``). Their
mail comes from the portal's own senders (:data:`PORTAL_OTP_SENDERS`); the apply host
scopes only links, and to that exact tenant host: widened to the whole domain, another
company's verification link would match."""


def _apply_host_scope(host: str) -> str | None:
    """The sender domain an apply host stands for: its registrable domain from the Public
    Suffix List (``careers.acme.co.in`` -> ``acme.co.in``, never ``co.in``), the exact
    host on a shared platform or an ATS tenant, or None for a bare public suffix or an
    IP address."""
    registrable = registrable_domain(host)
    if registrable is None:
        return None
    if registrable in SHARED_HOST_DOMAINS or registrable in TENANT_HOST_DOMAINS:
        return host
    return registrable


def otp_sender_domains(portal: PortalKind, apply_host: str | None = None) -> list[str]:
    """The sender domains to scope an OTP fetch to: the portal's known senders plus the
    registrable domain of the apply host (for company-run portals and the testbed)."""
    domains = list(PORTAL_OTP_SENDERS.get(portal, ()))
    if apply_host:
        host = apply_host.split(":")[0].strip().lower().rstrip(".")
        scope = _apply_host_scope(host) if host else None
        if scope is not None:
            domains.append(scope)
    seen: dict[str, None] = dict.fromkeys(d for d in domains if d)
    return list(seen)


_MIN_SENDER_NAME = 5
"""Shorter names ("ibm", "bny") could be another firm's domain: not used to widen."""


def otp_sender_name(company: str | None) -> str | None:
    """The employer's compact name ("Acme Global Ltd." -> ``acmeglobal``) for matching
    the employer's own mail domain (:func:`sender_named`), or None when too short.

    Seen live: Oracle Recruiting Cloud (``*.oraclecloud.com``) mails the verification
    code from the employer's domain, never from the apply host's."""
    if not company:
        return None
    name = re.sub(r"[^a-z0-9]", "", normalize_company(company))
    return name if len(name) >= _MIN_SENDER_NAME else None


def sender_named(sender_domain: str, names: Iterable[str]) -> bool:
    """True when ``sender_domain``'s registrable domain is exactly one of ``names``
    plus a public suffix (``mail.acmeglobal.com`` for ``acmeglobal``), never a shared
    host. The caller still requires the sender domain to be authenticated (DMARC)."""
    registrable = registrable_domain(sender_domain)
    if registrable is None or registrable in SHARED_HOST_DOMAINS:
        return False
    if registrable != registrable_domain(sender_domain, icann_only=True):
        return False  # a tenant on a private suffix (acmeglobal.github.io): anyone's
    label = registrable.split(".", 1)[0].replace("-", "")
    return label in {n for n in names if len(n) >= _MIN_SENDER_NAME}


def _texts(message: MailMessage) -> list[str]:
    texts = [message.subject, message.text]
    if message.html:
        texts.append(html_to_text(message.html))
    return [t for t in texts if t]


_ACCOUNT_ALERT = re.compile(
    r"reset (?:your )?password|password reset|forgot (?:your )?password|"
    r"change (?:your )?password|recover (?:your )?account|account recovery|"
    r"new (?:sign[- ]?in|log[- ]?in)|(?:sign[- ]?in|log[- ]?in) attempt|"
    r"unusual (?:sign[- ]?in|log[- ]?in|activity)|"
    r"someone (?:is )?(?:trying|tried) to (?:sign|log) ?in|was this you",
    re.IGNORECASE,
)


def is_account_alert_text(text: str) -> bool:
    """True when ``text`` reads like a password-reset, recovery or sign-in alert."""
    return bool(_ACCOUNT_ALERT.search(text[:3000]))


def looks_like_account_alert(message: MailMessage) -> bool:
    """True for a password-reset, account-recovery or sign-in alert mail. Its code
    unlocks the member's account, not an application, so ``fill_otp`` never uses it:
    an employer's form asking for "the code we emailed you" must not get it (B4, SEC1).
    Plain sign-in codes stay usable for portal sign-in (B5)."""
    return any(_ACCOUNT_ALERT.search(text[:3000]) for text in _texts(message))


def looks_like_otp_mail(subject: str, text: str) -> bool:
    """True when an email carries a login or verification code (never a to-do, never
    shown to a model)."""
    return bool(OTP_PHRASES.search(subject) or OTP_PHRASES.search(text[:3000]))


def _is_code(token: str) -> bool:
    compact = token.replace("-", "").replace(" ", "")
    if _YEAR.fullmatch(compact):
        return False
    has_digit = any(ch.isdigit() for ch in compact)
    # All-letter tokens ("CODE", "HELLO") are words, not codes.
    return has_digit and 4 <= len(compact) <= 8


def _code_after_phrases(text: str) -> str | None:
    for phrase in OTP_PHRASES.finditer(text):
        window = text[phrase.end() : phrase.end() + _LOOKAHEAD_CHARS]
        for match in _CODE.finditer(window):
            token = match.group(1)
            if _is_code(token):
                return token.replace(" ", "").replace("-", "")
    return None


def extract_code(message: MailMessage) -> str | None:
    """Return the OTP code in ``message``, found right after an OTP phrase, or None."""
    for text in _texts(message):
        code = _code_after_phrases(text)
        if code is not None:
            return code
    return None


def _candidate_links(message: MailMessage) -> Iterable[str]:
    if message.html:
        yield from _HREF.findall(message.html)
    yield from _LINK.findall(message.text)


def has_verification_link(message: MailMessage) -> bool:
    """True when ``message`` holds any link that looks like a verification or sign-in
    link, on any host (used to keep such mail away from models and storage)."""
    for raw in _candidate_links(message):
        try:
            parts = urlsplit(raw.strip())
        except ValueError:
            continue
        if parts.scheme in {"http", "https"} and _LINK_HINT.search(parts.path + "?" + parts.query):
            return True
    return False


_ANY_LINK = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+", re.IGNORECASE)


def scrub_text(text: str) -> str:
    """Text safe to show a model or store as a snippet: every link becomes ``[link]``
    (verification tokens live in URLs) and code-like tokens are masked (B4, SEC1)."""
    return redact_codes(_ANY_LINK.sub("[link]", text))


_LINK_TOKEN = re.compile(r"<?\[link\]>?|<\s*>")


def readable_snippet(text: str, limit: int) -> str:
    """The start of a mail as a person reads it: scrubbed like :func:`scrub_text`, with
    the link placeholders (``<[link]>``) dropped, whitespace collapsed and the cut made
    at a word."""
    words = _LINK_TOKEN.sub(" ", scrub_text(text)).split()
    out = " ".join(words)
    if len(out) <= limit:
        return out
    cut = out[: limit - 1].rsplit(" ", 1)[0] if " " in out[: limit - 1] else out[: limit - 1]
    return cut.rstrip(" ,.;:-") + "…"


def extract_link(message: MailMessage, allowed_domains: Sequence[str]) -> str | None:
    """Return a verification link whose host is one of ``allowed_domains`` (or a
    subdomain), or None. There is no fallback to other hosts (B4)."""
    for raw in _candidate_links(message):
        link = raw.strip().rstrip(".,;")
        try:
            parts = urlsplit(link)
        except ValueError:
            continue
        host = (parts.hostname or "").lower()
        if parts.scheme not in {"http", "https"} or not host:
            continue
        if not any(domain_matches(host, d) for d in allowed_domains):
            continue
        if _LINK_HINT.search(parts.path + "?" + parts.query):
            return link
    return None


_TOKEN = re.compile(_EDGE_BEFORE + r"(\d{3}[- ]\d{3}|[A-Za-z0-9]{4,8})" + _EDGE_AFTER)


def redact_codes(text: str) -> str:
    """Mask code-like tokens (4-8 characters with a digit) in ``text`` so a snippet can
    never leak an OTP into a model run or the database (SEC1, B4)."""
    return _TOKEN.sub(lambda m: "#" * len(m.group(0)) if _is_code(m.group(0)) else m.group(0), text)
