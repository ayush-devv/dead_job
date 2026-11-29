"""BF2 confirmation detection (A6, E2, R1, ADR-0005 backstop).

An application counts as submitted **only** when a confirmation URL or confirmation text
appears. A form still on screen is ``unknown``. The same detector runs after every
``act`` (the backstop: a "Next" that secretly submitted is caught and recorded as
``submitted_unplanned``) and after ``submit_application``.

A hostile page that fakes a confirmation can only make the engine *stop* applying to
that job (the key is consumed), never apply twice: the detector fails closed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from snoozehire.contracts.jobs import PortalKind

__all__ = ["Confirmation", "detect_confirmation"]

_URL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"/thanks?(?:[/?#.]|$)",
        r"/thank[-_]?you",
        r"/confirmation(?:[/?#.]|$)",
        r"/application[-_/]?(?:submitted|complete|completed|received|confirmation|sent)",
        r"/applied(?:[/?#]|$)",
        r"/submitted(?:[/?#]|$)",
        r"jobTasks/completed/application",
        r"[?&](?:submitted|applied)=(?:1|true)",
    )
)

_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bapplication (?:has been |was |is )?(?:successfully )?(?:submitted|sent|received)\b",
        r"\b(?:we(?:'ve| have)?|we) received your application\b",
        r"\byour application (?:has been|was) (?:successfully )?(?:submitted|sent|received|"
        r"completed)\b",
        r"\byour application was sent to\b",
        r"\bthanks? (?:you )?for (?:applying|your application)\b",
        r"\bthank you for (?:applying|your application|submitting your application)\b",
        r"\byou applied for this job\b",
        r"\bsuccessfully (?:submitted|applied)\b",
        r"\bapplication complete\b",
    )
)

_PORTAL_TEXT: dict[PortalKind, tuple[re.Pattern[str], ...]] = {
    PortalKind.LINKEDIN: (re.compile(r"\bapplication sent\b", re.IGNORECASE),),
    PortalKind.LEVER: (re.compile(r"\bapplication submitted!", re.IGNORECASE),),
    PortalKind.WORKDAY: (re.compile(r"\bcongratulations!?\b.{0,80}\bapplication", re.IGNORECASE),),
}

_SPACE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class Confirmation:
    """A detected confirmation: the matching URL and/or a short text excerpt."""

    url: str | None = None
    text: str | None = None

    @property
    def summary(self) -> str:
        """A short human-readable description for logs (PR-6)."""
        parts = [p for p in (self.url and f"url={self.url}", self.text and f"text={self.text!r}")]
        return ", ".join(p for p in parts if p)


def _excerpt(text: str, match: re.Match[str], width: int = 60) -> str:
    start = max(0, match.start() - width)
    end = min(len(text), match.end() + width)
    return text[start:end].strip()[:200]


def detect_confirmation(
    url: str, text: str, *, portal: PortalKind | None = None
) -> Confirmation | None:
    """Return a :class:`Confirmation` when ``url`` or the visible ``text`` shows one."""
    url_hit: str | None = None
    path = urlsplit(url).path + ("?" + urlsplit(url).query if urlsplit(url).query else "")
    if any(p.search(path) for p in _URL_PATTERNS):
        url_hit = url
    flat = _SPACE.sub(" ", text)
    patterns = _TEXT_PATTERNS + (_PORTAL_TEXT.get(portal, ()) if portal is not None else ())
    text_hit: str | None = None
    for pattern in patterns:
        match = pattern.search(flat)
        if match:
            text_hit = _excerpt(flat, match)
            break
    if url_hit is None and text_hit is None:
        return None
    return Confirmation(url=url_hit, text=text_hit)
