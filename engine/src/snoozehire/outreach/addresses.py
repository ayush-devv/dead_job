"""Email-address helpers: extraction from post text, work-email pattern guesses, and
domain classification (free mail, disposable, role accounts) (O1, O2, BF24, D5).

Everything here is deterministic and offline. Verifying that an address exists is the
job of :mod:`snoozehire.outreach.reacher`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

__all__ = [
    "DISPOSABLE_DOMAINS",
    "FREE_MAIL_DOMAINS",
    "PATTERNS",
    "ROLE_LOCAL_PARTS",
    "candidate_addresses",
    "clean_name_part",
    "extract_emails",
    "is_disposable",
    "is_free_mail",
    "is_role_address",
    "registrable_domain",
    "registrable_label",
]

PATTERNS: tuple[str, ...] = (
    "{f}.{l}",
    "{f}{l}",
    "{f}",
    "{fi}{l}",
    "{f}_{l}",
    "{f}{li}",
    "{fi}.{l}",
    "{l}.{f}",
)
"""Common work-email patterns, most likely first: f=first name, l=last name, fi/li initials."""

FREE_MAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "yahoo.co.in",
        "yahoo.co.uk",
        "ymail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
        "zoho.com",
        "zohomail.in",
        "rediffmail.com",
        "gmx.com",
        "gmx.de",
        "mail.com",
        "yandex.com",
        "yandex.ru",
        "qq.com",
        "163.com",
        "tutanota.com",
    }
)
"""Personal mail providers: never a company domain (O2, D5)."""

DISPOSABLE_DOMAINS: frozenset[str] = frozenset(
    {
        "mailinator.com",
        "guerrillamail.com",
        "10minutemail.com",
        "temp-mail.org",
        "tempmail.com",
        "trashmail.com",
        "yopmail.com",
        "sharklasers.com",
        "getnada.com",
        "dispostable.com",
        "maildrop.cc",
        "throwawaymail.com",
    }
)
"""Throwaway mailbox providers (BF24)."""

ROLE_LOCAL_PARTS: frozenset[str] = frozenset(
    {
        "hr",
        "careers",
        "career",
        "jobs",
        "job",
        "hiring",
        "recruiting",
        "recruitment",
        "recruiter",
        "talent",
        "people",
        "resume",
        "resumes",
        "cv",
        "apply",
        "info",
        "contact",
        "admin",
        "office",
        "support",
        "hello",
        "team",
    }
)
"""Local parts of role (team) mailboxes (BF24). Not a block: posts often name them."""

_MULTI_PART_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.in",
        "net.in",
        "org.in",
        "firm.in",
        "gen.in",
        "ind.in",
        "ac.in",
        "co.uk",
        "org.uk",
        "ac.uk",
        "com.au",
        "net.au",
        "org.au",
        "co.nz",
        "com.sg",
        "com.br",
        "co.jp",
        "co.za",
        "com.mx",
        "com.cn",
        "com.hk",
        "co.kr",
        "com.tr",
        "co.il",
    }
)

_EMAIL = re.compile(
    r"(?<![\w.+-])([a-z0-9][a-z0-9._%+-]{0,63})@([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)",
    re.IGNORECASE,
)
_OBFUSCATED_AT = re.compile(
    r"\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|\s+at\s+)\s*", re.IGNORECASE
)
_OBFUSCATED_DOT = re.compile(
    r"\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|\s+dot\s+)\s*", re.IGNORECASE
)
_OBFUSCATED = re.compile(
    r"([a-z0-9][a-z0-9._%+-]{0,63})"
    r"\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\})\s*"
    r"([a-z0-9-]+(?:\s*(?:\.|\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\})\s*[a-z0-9-]+)+)",
    re.IGNORECASE,
)


def extract_emails(text: str) -> list[str]:
    """Return the addresses in ``text`` in order, lower-cased and de-duplicated.

    Handles plain addresses and the usual obfuscations ``name [at] company [dot] com``.
    """
    found: list[str] = []
    for match in _EMAIL.finditer(text):
        found.append(f"{match.group(1)}@{match.group(2)}".lower().rstrip("."))
    for match in _OBFUSCATED.finditer(text):
        domain = _OBFUSCATED_DOT.sub(".", match.group(2))
        domain = re.sub(r"\s*\.\s*", ".", domain)
        found.append(f"{match.group(1)}@{domain}".lower())
    return list(dict.fromkeys(e for e in found if "." in e.rpartition("@")[2]))


def _domain(address_or_domain: str) -> str:
    return address_or_domain.strip().lower().rpartition("@")[2].rstrip(".")


def is_free_mail(address_or_domain: str) -> bool:
    """True for personal mail providers such as gmail.com (O2, D5)."""
    return _domain(address_or_domain) in FREE_MAIL_DOMAINS


def is_disposable(address_or_domain: str) -> bool:
    """True for throwaway mailbox providers (BF24)."""
    return _domain(address_or_domain) in DISPOSABLE_DOMAINS


def is_role_address(address: str) -> bool:
    """True for team mailboxes such as careers@ or hr@ (BF24)."""
    local = address.strip().lower().partition("@")[0]
    base = re.split(r"[+._-]", local, maxsplit=1)[0]
    return local in ROLE_LOCAL_PARTS or base in ROLE_LOCAL_PARTS


def registrable_domain(address_or_domain: str) -> str:
    """The registrable domain: ``mail.eu.acme.co.in`` -> ``acme.co.in``.

    A small built-in suffix table covers the common two-part suffixes; anything else
    keeps the last two labels.
    """
    labels = [p for p in _domain(address_or_domain).split(".") if p]
    if len(labels) <= 2:
        return ".".join(labels)
    if ".".join(labels[-2:]) in _MULTI_PART_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def registrable_label(address_or_domain: str) -> str:
    """The organisation label of the registrable domain: ``acme.co.in`` -> ``acme``."""
    return registrable_domain(address_or_domain).split(".", 1)[0]


def clean_name_part(part: str) -> str:
    """ASCII-fold and keep only letters: ``"Zoë"`` -> ``"zoe"``."""
    folded = unicodedata.normalize("NFKD", part).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z]", "", folded)


_HONORIFICS = frozenset({"mr", "mrs", "ms", "miss", "dr", "prof", "sir"})


def candidate_addresses(
    name: str, domain: str, patterns: Iterable[str] = PATTERNS
) -> list[tuple[str, str]]:
    """Return ``(pattern, address)`` guesses for a person at ``domain`` (O1).

    Only real-looking names produce guesses; a single-word name yields first-name
    patterns only. Credentials such as "PhD" in parentheses are dropped.
    """
    without_brackets = re.sub(r"\(.*?\)|\[.*?\]", " ", name)
    words = [clean_name_part(w) for w in re.split(r"[\s,|]+", without_brackets)]
    bits = [w for w in words if w and w not in _HONORIFICS]
    domain = _domain(domain)
    if not bits or not domain or "." not in domain:
        return []
    first = bits[0]
    last = bits[-1] if len(bits) > 1 else ""
    out: list[tuple[str, str]] = []
    for pattern in patterns:
        if not last and ("{l}" in pattern or "{li}" in pattern):
            continue
        local = pattern.format(f=first, l=last, fi=first[:1], li=last[:1])
        out.append((pattern, f"{local}@{domain}"))
    return list(dict.fromkeys(out))
