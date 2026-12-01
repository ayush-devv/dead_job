"""Which text message is the code a site just sent, and the code in it (B4, SEC1).

A phone receives codes from banks, shops and the member's other accounts as well, and a
code typed into the wrong site gives that site the member's other account. So a text is
used only when all of these hold:

* it arrived after the form asked for a code, within the code window;
* it names the site: the employer's own domain label, the company's name or the job
  platform the page is on (:func:`site_words`), as whole words; the big identity
  providers (LinkedIn, Google, Apple, Microsoft, ...) never count, since their codes
  sign in to the member's own accounts;
* it is not about money (a bank or payment code) nor a password-reset or sign-in alert;
* it has exactly one code-shaped number next to a code word ("code", "OTP", "PIN",
  "verification code"); masked numbers ("card ending in 1234") are not codes. Two
  candidates mean no code: never guess.

Only the newest text that names the site is read; a code it does not clearly carry is
not looked for in older texts (a resend makes the first code stale).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from snoozehire.contracts.jobs import normalize_company
from snoozehire.mail.otp import OTP_PHRASES, is_account_alert_text

__all__ = ["TextMessage", "code_in", "names_site", "pick_code", "site_words"]


@dataclass(frozen=True, slots=True)
class TextMessage:
    """One received text. ``text`` and ``sender`` are never logged or shown to a model."""

    received_at: datetime
    text: str
    sender: str = ""

    def __repr__(self) -> str:  # never print the text
        return f"TextMessage(received_at={self.received_at.isoformat()}, chars={len(self.text)})"


_NEVER_WORDS = frozenset(
    {
        "linkedin",
        "google",
        "gmail",
        "youtube",
        "microsoft",
        "outlook",
        "live",
        "apple",
        "icloud",
        "facebook",
        "meta",
        "instagram",
        "whatsapp",
        "twitter",
        "github",
        "okta",
        "yahoo",
    }
)
"""Identity providers: their codes sign in to the member's own accounts, never to a
careers site, so a text naming them is never taken for the site's."""
_MIN_WORD = 3

_PHRASE = re.compile(OTP_PHRASES.pattern + r"|\bcode\b|\bpin\b|\bpasscode\b|\botp\b", re.IGNORECASE)
_CANDIDATE = re.compile(r"(?<![\w/.\-+])(\d{3}[- ]\d{3}|\d{4,8})(?![\w/\-]|[.:,]\d)")
_YEAR = re.compile(r"^(19|20)\d{2}$")
_MASKED = re.compile(
    r"(?:ending|ends) (?:in|with)[:\s]*[x*•]*\s?\d+|[x*•]{2,}[\s-]?\d{2,6}", re.IGNORECASE
)
_MONEY = re.compile(
    r"₹|\$|€|£|\b(?:rs|inr|usd)\.?\s?\d|"
    r"\b(?:txn|transaction|debit(?:ed)?|credit(?:ed)?|a/c|acct|upi|net ?banking|card|"
    r"payment|transfer|withdrawal|beneficiary|loan|emi|wallet|balance|purchase)\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
_BEFORE = 24
"""Characters before a code word a code may sit in ("482913 is your OTP")."""
_AFTER = 40
"""Characters after a code word a code may sit in ("Your code is: 482913")."""


def _word(value: str | None) -> str | None:
    word = " ".join((value or "").lower().split())
    if len(word) < _MIN_WORD or word in _NEVER_WORDS:
        return None
    return word


def site_words(
    *, company: str | None, employer_domain: str | None, platform: str | None = None
) -> tuple[str, ...]:
    """The names a text from this site carries: the company's name (legal suffixes
    dropped), the first label of ``employer_domain`` (the employer's own domain, never
    a job platform's: see :func:`snoozehire.browser.hosts.employer_domain`), and the
    job ``platform`` the page is on (pass it only when the page's host is that
    platform's). Identity providers and names shorter than 3 letters are left out;
    empty means no text can be matched to the site."""
    words: list[str] = []
    if company:
        words.append(normalize_company(company))
    if employer_domain:
        words.append(employer_domain.split(".", 1)[0])
    if platform:
        words.append(platform)
    clean = (_word(w) for w in words)
    return tuple(dict.fromkeys(w for w in clean if w))


def names_site(text: str, words: Iterable[str]) -> bool:
    """True when ``text`` names one of ``words`` as a whole word or phrase."""
    lowered = text.lower()
    return any(re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", lowered) for word in words)


def _windows(text: str) -> list[tuple[int, int]]:
    """Where a code may sit: near each code word, within that word's sentence."""
    ends = [m.end() for m in _SENTENCE_END.finditer(text)]
    windows: list[tuple[int, int]] = []
    for phrase in _PHRASE.finditer(text):
        start = max((e for e in ends if e <= phrase.start()), default=0)
        stop = min((e for e in ends if e > phrase.end()), default=len(text))
        windows.append((max(start, phrase.start() - _BEFORE), min(stop, phrase.end() + _AFTER)))
    return windows


def code_in(text: str) -> str | None:
    """The one code next to a code word in ``text``, or None (none, or more than one)."""
    cleaned = _MASKED.sub(lambda m: " " * len(m.group(0)), text)
    windows = _windows(cleaned)
    if not windows:
        return None
    found: set[str] = set()
    for match in _CANDIDATE.finditer(cleaned):
        token = match.group(1)
        if _YEAR.fullmatch(token):
            continue
        if any(match.start() < hi and match.end() > lo for lo, hi in windows):
            found.add(re.sub(r"[- ]", "", token))
    return next(iter(found)) if len(found) == 1 else None


def pick_code(
    texts: Sequence[TextMessage],
    words: Sequence[str],
    *,
    earliest: datetime,
    latest: datetime,
) -> str | None:
    """The code the site sent: from the newest text in the window that names the site
    and is not about money or an account alert (see the module docstring)."""
    if not words:
        return None
    for text in sorted(texts, key=lambda t: t.received_at, reverse=True):
        if not earliest <= text.received_at <= latest:
            continue
        if _MONEY.search(text.text) or is_account_alert_text(text.text):
            continue
        if not names_site(f"{text.sender}\n{text.text}", words):
            continue
        if not _PHRASE.search(text.text):
            continue
        return code_in(text.text)
    return None
