"""BF2 confirmation detection (A6, E2, R1, ADR-0005 backstop).

An application counts as submitted **only** when a confirmation URL or confirmation text
appears. A form still on screen is ``unknown``. The same detector runs after every
``act`` (the backstop: a "Next" that secretly submitted is caught and recorded as
``submitted_unplanned``) and after ``submit_application``.

Detection is **change-based** (:class:`ConfirmationTracker`): a session remembers every
confirmation signal it has already seen (confirmation URLs and short text excerpts) and
only a *new* one counts. Untrusted page text such as a "Thanks for applying!" footer on
the job page, or an apply link carrying ``?applied=1``, therefore never switches the
backstop off, and never makes ``submit_application`` report a submit that did not
happen. Conditional wording ("Once your application is submitted, ...") is not a
confirmation at all.

A hostile page that fakes a confirmation can only make the engine *stop* applying to
that job (the key is consumed), never apply twice: the detector fails closed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from snoozehire.contracts.jobs import PortalKind

__all__ = [
    "Confirmation",
    "ConfirmationSignals",
    "ConfirmationTracker",
    "confirmation_signals",
    "detect_confirmation",
]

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
        r"/myapply/saveApply\b",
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
    # Naukri's confirmation page (/myapply/saveApply) says: Applied to "<job title>".
    PortalKind.NAUKRI: (re.compile(r"\bapplied to\s*[\"“]", re.IGNORECASE),),
}

_CONDITIONAL = re.compile(
    r"\b(?:once|when|whenever|after|if|before|until|unless|as soon as)\b[^.!?\n]{0,40}$",
    re.IGNORECASE,
)
"""Wording right before a match that makes it a condition, not a statement (FAQ text)."""

_SPACE = re.compile(r"\s+")
_KEY_WIDTH = 30
"""Context kept on each side of a text match to tell two occurrences apart."""
_LINE_KEY_MAX = 200
"""A visible line up to this length is its own key; longer ones keep context only."""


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


@dataclass(frozen=True, slots=True)
class ConfirmationSignals:
    """Every confirmation signal of one document: its URL hit and its text matches."""

    url: str | None
    """The document URL (fragment stripped) when it is a confirmation URL."""
    keys: tuple[str, ...]
    """One normalised key per text match (the match plus a little context)."""
    excerpts: tuple[str, ...]
    """A readable excerpt per text match, aligned with :attr:`keys`."""

    @property
    def found(self) -> bool:
        """True when the document shows any confirmation signal."""
        return self.url is not None or bool(self.keys)

    def confirmation(self) -> Confirmation | None:
        """The whole document as a :class:`Confirmation` (None without any signal)."""
        if not self.found:
            return None
        return Confirmation(url=self.url, text=self.excerpts[0] if self.excerpts else None)


def _excerpt(text: str, start: int, end: int, width: int = 60) -> str:
    return text[max(0, start - width) : min(len(text), end + width)].strip()[:200]


def _conditional(text: str, match: re.Match[str]) -> bool:
    """True when the match is a condition ("once your application is submitted")."""
    return bool(_CONDITIONAL.search(text[max(0, match.start() - 60) : match.start()]))


def _strip_fragment(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    return urlunsplit(parts._replace(fragment=""))


def confirmation_signals(
    url: str, text: str, *, portal: PortalKind | None = None
) -> ConfirmationSignals:
    """Collect every confirmation signal of one document (URL hit and text matches)."""
    try:
        parts = urlsplit(url)
        path = parts.path + ("?" + parts.query if parts.query else "")
    except ValueError:
        path = ""
    url_hit = _strip_fragment(url) if any(p.search(path) for p in _URL_PATTERNS) else None
    patterns = _TEXT_PATTERNS + (_PORTAL_TEXT.get(portal, ()) if portal is not None else ())
    lines = [line for line in (_SPACE.sub(" ", raw).strip() for raw in text.splitlines()) if line]
    flat = " ".join(lines)
    # (pattern index, start in flat, key, excerpt). Each match is keyed by the visible line
    # (innerText block) that holds it, so the same footer on two steps is one signal while
    # a confirmation page is a new one; the readable excerpt spans neighbouring lines.
    found: list[tuple[int, int, str, str]] = []
    offset = 0
    for line in lines:
        for index, match in _matches(line, patterns):
            start, end = offset + match.start(), offset + match.end()
            found.append((index, start, _line_key(line, match), _excerpt(flat, start, end)))
        offset += len(line) + 1
    if not found:  # a confirmation split over two blocks ("Thank you" / "for applying")
        for index, match in _matches(flat, patterns):
            lo = max(0, match.start() - _KEY_WIDTH)
            key = flat[lo : match.end() + _KEY_WIDTH].strip().lower()
            found.append((index, match.start(), key, _excerpt(flat, match.start(), match.end())))
    found.sort(key=lambda item: (item[0], item[1]))
    return ConfirmationSignals(
        url=url_hit,
        keys=tuple(item[2] for item in found),
        excerpts=tuple(item[3] for item in found),
    )


def _matches(text: str, patterns: tuple[re.Pattern[str], ...]) -> list[tuple[int, re.Match[str]]]:
    """Every non-conditional match of ``patterns`` in ``text`` (one per span), with the
    index of the pattern that found it."""
    found: list[tuple[int, re.Match[str]]] = []
    seen: set[tuple[int, int]] = set()
    for index, pattern in enumerate(patterns):
        for match in pattern.finditer(text):
            span = (match.start(), match.end())
            if span in seen or _conditional(text, match):
                continue
            seen.add(span)
            found.append((index, match))
    return found


def _line_key(line: str, match: re.Match[str]) -> str:
    if len(line) <= _LINE_KEY_MAX:
        return line.lower()
    start = max(0, match.start() - 2 * _KEY_WIDTH)
    return line[start : match.end() + 2 * _KEY_WIDTH].lower()


def detect_confirmation(
    url: str, text: str, *, portal: PortalKind | None = None
) -> Confirmation | None:
    """Return a :class:`Confirmation` when ``url`` or the visible ``text`` shows one."""
    return confirmation_signals(url, text, portal=portal).confirmation()


class ConfirmationTracker:
    """Remembers the confirmation signals a session has seen; reports only new ones (BF2).

    The baseline is never a switch that turns the backstop off: a signal that was on the
    landing page stays known, and any *other* confirmation URL or text that appears
    later still counts.
    """

    def __init__(self, portal: PortalKind | None = None) -> None:
        self._portal = portal
        self._urls: set[str] = set()
        self._keys: set[str] = set()

    @property
    def baseline(self) -> bool:
        """True when some confirmation-like signal was already seen in this session."""
        return bool(self._urls or self._keys)

    def signals(self, url: str, text: str) -> ConfirmationSignals:
        """The signals of one document (nothing is remembered)."""
        return confirmation_signals(url, text, portal=self._portal)

    def new(self, documents: list[tuple[str, str]]) -> Confirmation | None:
        """The first confirmation in ``documents`` (``(url, text)`` pairs) that was not seen
        before, without remembering anything."""
        for url, text in documents:
            signals = self.signals(url, text)
            url_new = signals.url is not None and signals.url not in self._urls
            pairs = zip(signals.keys, signals.excerpts, strict=True)
            fresh = [excerpt for key, excerpt in pairs if key not in self._keys]
            if url_new or fresh:
                shown = fresh or list(signals.excerpts)
                return Confirmation(url=signals.url, text=shown[0] if shown else None)
        return None

    def absorb(self, documents: list[tuple[str, str]]) -> None:
        """Remember every signal in ``documents``."""
        for url, text in documents:
            signals = self.signals(url, text)
            if signals.url is not None:
                self._urls.add(signals.url)
            self._keys.update(signals.keys)

    def check(self, documents: list[tuple[str, str]]) -> Confirmation | None:
        """:meth:`new`, then remember everything in ``documents``."""
        found = self.new(documents)
        self.absorb(documents)
        return found
