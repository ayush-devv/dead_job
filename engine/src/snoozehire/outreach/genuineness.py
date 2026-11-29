"""The O2 genuineness check: is this poster really hiring for this company?

Both must hold, otherwise the post is skipped (O2 ``[A]``):

1. **Company match:** the poster's current company on LinkedIn (their profile, or the
   headline shown on the post) matches the company the post hires for.
2. **Domain match:** the address's domain belongs to that company: its organisation
   label matches the company name, or it is one of the company's own domains seen in
   the post (for example its careers site). Personal mail (gmail.com...) and
   disposable domains never match.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from rapidfuzz import fuzz

from snoozehire.contracts.jobs import normalize_company

from .addresses import is_disposable, is_free_mail, registrable_domain, registrable_label
from .models import GenuinenessResult

__all__ = [
    "check_genuineness",
    "companies_match",
    "company_from_headline",
    "domain_matches_company",
]

_HEADLINE_AT = re.compile(
    r"(?:\bat\b|@|\bwith\b|\bfor\b|\|)\s*([A-Z0-9][\w&.,' -]{1,80}?)\s*(?:$|\||•|·|,|\(|-\s|\u2013|—|\bhiring\b)",
    re.IGNORECASE,
)
_HEADLINE_COMMA = re.compile(
    r"^[^,|@]*?\b(?:founder|co-founder|ceo|cto|coo|vp|manager|recruiter|lead|director|partner|"
    r"head of [\w ]+?|engineer|hr|talent [\w ]+?|principal)\s*,\s*([A-Z0-9][\w&.' -]{1,80}?)\s*(?:$|\||•|·|\()",
    re.IGNORECASE,
)
_GENERIC_WORDS = frozenset(
    {
        "technologies",
        "technology",
        "tech",
        "labs",
        "lab",
        "software",
        "systems",
        "solutions",
        "services",
        "group",
        "global",
        "india",
        "the",
        "and",
        "of",
        "digital",
        "consulting",
        "ai",
        "io",
        "hq",
        "company",
    }
)


def company_from_headline(headline: str) -> str | None:
    """Pull the current company from a LinkedIn headline such as
    ``"Engineering Manager at Acme Robotics | Hiring"`` (best effort)."""
    text = headline.strip()
    match = _HEADLINE_AT.search(text) or _HEADLINE_COMMA.search(text)
    if match is None:
        return None
    company = match.group(1).strip(" .,-")
    return company or None


def companies_match(a: str, b: str) -> bool:
    """True when two company names denote the same company (normalised, fuzzy)."""
    left, right = normalize_company(a), normalize_company(b)
    if not left or not right:
        return False
    if left == right:
        return True
    if fuzz.token_set_ratio(left, right) >= 92:
        return True
    shorter, longer = sorted((left, right), key=len)
    return re.search(rf"\b{re.escape(shorter)}\b", longer) is not None and len(shorter) >= 4


def _compact(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize_company(name))


def domain_matches_company(
    email_or_domain: str, company: str, company_domains: Sequence[str] = ()
) -> bool:
    """True when the address's domain plausibly belongs to ``company`` (O2)."""
    if is_free_mail(email_or_domain) or is_disposable(email_or_domain):
        return False
    domain = registrable_domain(email_or_domain)
    if domain in {registrable_domain(d) for d in company_domains if d}:
        return True
    label = re.sub(r"[^a-z0-9]", "", registrable_label(email_or_domain))
    compact = _compact(company)
    if not label or not compact:
        return False
    if label == compact:
        return True
    words = [w for w in normalize_company(company).split() if w not in _GENERIC_WORDS]
    significant = "".join(words)
    if significant and (label == significant or label.startswith(significant)):
        return True
    if words and len(words[0]) >= 4 and label.startswith(words[0]):
        return True
    initials = "".join(w[0] for w in normalize_company(company).split())
    return len(initials) >= 3 and label == initials


def check_genuineness(
    *,
    post_company: str,
    poster_company: str | None,
    email: str,
    company_domains: Sequence[str] = (),
) -> GenuinenessResult:
    """Run the O2 check for one contact address."""
    reasons: list[str] = []
    if poster_company is None:
        company_ok = False
        reasons.append("the poster's current company is unknown")
    else:
        company_ok = companies_match(poster_company, post_company)
        if not company_ok:
            reasons.append(
                f"the poster works at {poster_company!r}, not the post's company {post_company!r}"
            )
    domain_ok = domain_matches_company(email, post_company, company_domains)
    if not domain_ok:
        if is_free_mail(email):
            reasons.append("the address is a personal mailbox, not a company domain")
        else:
            reasons.append(f"the domain of {email!r} does not match {post_company!r}")
    return GenuinenessResult(
        passed=company_ok and domain_ok,
        company_match=company_ok,
        domain_match=domain_ok,
        reasons=reasons,
    )
