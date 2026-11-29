"""Skip rules on words and companies (BF14, A4, D5, S4).

* **Company blocklist:** compared after :func:`~snoozehire.contracts.jobs.normalize_company`,
  so "Acme Pvt. Ltd." is blocked by "acme".
* **Bad words** in the JD or the company "About": skipped, unless an exception phrase
  appears (for example a bad word "staffing" with the exception "not a staffing agency").
* **Clearance required:** skipped unless the member allows it.
* **Title exclude words:** whole words in the title.
* **Scam signs:** pay-to-apply, deposits or fees; never acted on (D5, S4).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from snoozehire.contracts.jobs import normalize_company

__all__ = [
    "WordRuleHit",
    "blocklisted",
    "clearance_required",
    "find_bad_word",
    "scam_signal",
    "title_excluded",
]

_CLEARANCE = re.compile(
    r"\b(?:security clearance|active clearance|clearance (?:is )?required|ts/sci|ts sci|"
    r"top secret|secret clearance|dv clearance|sc clearance|nv1|nv2|baseline clearance|"
    r"obtain (?:and maintain )?(?:a |an )?(?:[a-z]+ )?clearance|polygraph)\b",
    re.IGNORECASE,
)
_SCAM = re.compile(
    r"\b(?:registration fee|application fee|processing fee|security deposit|refundable deposit|"
    r"pay (?:a |the )?(?:small )?fee|pay to apply|training fee|joining fee|"
    r"send (?:your )?(?:aadhaar|pan card|passport|bank details)|"
    r"(?:contact|apply) (?:only )?(?:via|on|through) (?:whatsapp|telegram))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class WordRuleHit:
    """A rule that matched, with the matched words for the reason text (PR-6)."""

    word: str
    where: str


def _contains(text: str, phrase: str) -> bool:
    phrase = phrase.strip()
    if not phrase:
        return False
    return re.search(rf"(?<![\w]){re.escape(phrase)}(?![\w])", text, re.IGNORECASE) is not None


def blocklisted(company: str, blocklist: Iterable[str]) -> str | None:
    """Return the blocklist entry that matches ``company``, or None."""
    name = normalize_company(company) or company.strip().lower()
    for entry in blocklist:
        if entry.strip() and (normalize_company(entry) or entry.strip().lower()) == name:
            return entry
    return None


def find_bad_word(
    texts: Sequence[tuple[str, str]],
    bad_words: Iterable[str],
    exceptions: Iterable[str],
) -> WordRuleHit | None:
    """First bad word found in ``texts`` (``(where, text)`` pairs), unless any exception
    phrase appears in any of them (BF14)."""
    bad = [w for w in bad_words if w.strip()]
    if not bad:
        return None
    joined = "\n".join(text for _, text in texts)
    if any(_contains(joined, phrase) for phrase in exceptions):
        return None
    for where, text in texts:
        for word in bad:
            if _contains(text, word):
                return WordRuleHit(word=word, where=where)
    return None


def clearance_required(text: str) -> str | None:
    """The clearance phrase in a JD, or None (BF14)."""
    match = _CLEARANCE.search(text)
    return match.group(0) if match else None


def title_excluded(title: str, words: Iterable[str]) -> str | None:
    """The first excluded word found in the title, or None (BF14)."""
    return next((w for w in words if _contains(title, w)), None)


def scam_signal(text: str) -> str | None:
    """A pay-to-apply or ID-harvesting phrase, or None (D5, S4)."""
    match = _SCAM.search(text)
    return match.group(0) if match else None
