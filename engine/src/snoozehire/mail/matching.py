"""Match a job email to one of the member's opportunities (E3, E1, X8).

The company is read from the subject ("Thanks for applying to Acme"), the ATS sender
(``acme@myworkday.com``), the display name ("Acme Talent Team") or the sender's own
domain, then compared with :func:`normalize_company`. Several open applications at the
same company are told apart by the job title or requisition ID in the mail; when that
is still ambiguous nothing is matched (the event waits for the member) rather than
guessing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from urllib.parse import urlsplit

from snoozehire.contracts.connectors import MailMessage
from snoozehire.contracts.jobs import (
    POST_SUBMIT_STATES,
    LifecycleState,
    Opportunity,
    normalize_company,
    normalize_title,
)

from .filters import ATS_SENDER_DOMAINS, is_linkedin, registrable_domain
from .parse import address_domain, domain_matches

__all__ = [
    "MATCHABLE_STATES",
    "extract_companies",
    "extract_company",
    "match_opportunity",
    "relates_to",
]

MATCHABLE_STATES: frozenset[LifecycleState] = POST_SUBMIT_STATES | {LifecycleState.UNKNOWN}
"""States in which an email can be about the application (E2; ``unknown`` too, BF2)."""

_END = r"(?= - | \u2013 | \| |!|,|\.\s| for | regarding |$)"
_SUBJECT_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"application was sent to (?P<c>.+?)$",
        r"application was viewed by (?P<c>.+?)$",
        r"your application to .+? at (?P<c>.+?)" + _END,
        r"thank(?:s| you)(?: so much)? for (?:your )?(?:appl(?:ying|ication)|interest) (?:to|at|in|with) (?P<c>.+?)"
        + _END,
        r"application (?:with|to) (?P<c>.+?)" + _END,
        r"application for .+? at (?P<c>.+?)" + _END,
        r"interview (?:with|at) (?P<c>.+?)" + _END,
        r" at (?P<c>[\w&. ]+?)$",
    )
)
_ROLE_WORDS = re.compile(
    r"\b(engineer|developer|analyst|intern|sde|consultant|manager|architect|scientist|role|position)\b|\d{5,}",
    re.IGNORECASE,
)
_SENDER_NOISE = re.compile(
    r"\b(careers?|recruiting|recruitment|hiring team|talent acquisition|talent team|talent|"
    r"human resources|hr|workday|notifications?|do not reply|no-?reply|team|jobs)\b|[()\"]",
    re.IGNORECASE,
)
_PREFIX = re.compile(r"^(?P<c>[^:|]{2,60}?)\s*[:|]\s")
_NOT_A_COMPANY = re.compile(
    r"\b(re|fwd?|interview|invitation|invite|application|update|reminder|action|required|"
    r"next steps?|your|assessment|offer|important|urgent|thank)\b",
    re.IGNORECASE,
)
_GENERIC_LOCALS = frozenset(
    {"workday", "noreply", "no-reply", "donotreply", "notifications", "jobs"}
)
_EMOJI = re.compile("[\U0001f300-\U0001faff☀-➿]")


def _clean(company: str) -> str:
    return company.strip(" !.™-").strip()


def _from_subject(subject: str) -> list[str]:
    found: list[str] = []
    for pattern in _SUBJECT_PATTERNS:
        match = pattern.search(subject)
        if match is not None:
            company = _clean(match.group("c"))
            if company and not _ROLE_WORDS.search(company):
                found.append(company)
    prefix = _PREFIX.match(subject)
    if prefix is not None and not _NOT_A_COMPANY.search(prefix.group("c")):
        found.append(_clean(prefix.group("c")))
    return found


def _from_sender(message: MailMessage) -> list[str]:
    local, _, domain = message.from_address.lower().partition("@")
    found: list[str] = []
    if domain_matches(domain, "myworkday.com") and local not in _GENERIC_LOCALS:
        found.append(local)
    name = " ".join(_SENDER_NOISE.sub(" ", message.from_name or "").split()).strip(" -@")
    if len(name) > 1 and not is_linkedin(domain) and name.lower() != "linkedin":
        found.append(name)
    if not any(domain_matches(domain, d) for d in ATS_SENDER_DOMAINS) and not is_linkedin(domain):
        label = registrable_domain(domain).split(".")[0]
        if label:
            found.append(label)
    return found


def extract_companies(message: MailMessage) -> list[str]:
    """Every plausible company name for a job email, best guess first."""
    subject = _EMOJI.sub("", message.subject).strip()
    names = [*_from_subject(subject), *_from_sender(message)]
    return list(dict.fromkeys(n for n in names if n))


def extract_company(message: MailMessage) -> str | None:
    """Best guess of the company a job email is from, or None."""
    names = extract_companies(message)
    return names[0] if names else None


def _compact(text: str) -> str:
    return text.replace(" ", "")


def _company_score(company: str, candidate: Opportunity) -> int:
    wanted = normalize_company(company)
    have = candidate.identity.company
    if not wanted or not have:
        return 0
    if wanted == have or _compact(wanted) == _compact(have):
        return 3
    shorter, longer = sorted((wanted, have), key=len)
    # Whole words only: "meta" must not match "metabase".
    if len(shorter) >= 4 and f" {shorter} " in f" {longer} ":
        return 2
    return 0


def _domain_score(message: MailMessage, candidate: Opportunity) -> int:
    sender = address_domain(message.from_address)
    if any(domain_matches(sender, d) for d in ATS_SENDER_DOMAINS) or is_linkedin(sender):
        return 0
    url = candidate.posting.apply_route.url or ""
    host = (urlsplit(url).hostname or "").lower() if url else ""
    if host and registrable_domain(host) == registrable_domain(sender):
        return 3
    label = registrable_domain(sender).split(".")[0]
    return 2 if label and label == _compact(candidate.identity.company) else 0


def _detail_score(message: MailMessage, candidate: Opportunity) -> int:
    text = normalize_title(f"{message.subject} {message.text[:2000]}")
    score = 0
    if candidate.identity.title and candidate.identity.title in text:
        score += 1
    requisition = candidate.identity.requisition_id
    if requisition and requisition in f"{message.subject} {message.text}".lower():
        score += 2
    return score


def _base_score(message: MailMessage, names: Sequence[str], candidate: Opportunity) -> int:
    company = max((_company_score(n, candidate) for n in names), default=0)
    return max(company, _domain_score(message, candidate))


def relates_to(
    message: MailMessage, companies: Sequence[str], opportunities: Sequence[Opportunity]
) -> bool:
    """True when ``message`` names the company of (or comes from the site of) any of
    ``opportunities``, in any state, even when no single one can be picked."""
    return any(_base_score(message, companies, o) >= 2 for o in opportunities)


def match_opportunity(
    message: MailMessage,
    companies: Sequence[str] | str | None,
    candidates: Sequence[Opportunity],
) -> Opportunity | None:
    """The single opportunity ``message`` is about, or None when none or several fit.

    ``companies`` are the names to try (see :func:`extract_companies`).
    """
    names = [companies] if isinstance(companies, str) else list(companies or [])
    scored: list[tuple[int, int, Opportunity]] = []
    for candidate in candidates:
        if candidate.state not in MATCHABLE_STATES:
            continue
        base = _base_score(message, names, candidate)
        if base >= 2:
            scored.append((base, _detail_score(message, candidate), candidate))
    if not scored:
        return None
    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    best = scored[0]
    ties = [s for s in scored if (s[0], s[1]) == (best[0], best[1])]
    return best[2] if len(ties) == 1 else None
