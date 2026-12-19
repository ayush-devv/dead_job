"""Bot walls, CAPTCHAs, sign-in walls and account warnings (BF5, B6, S7, H7, ADR-0005).

Nothing here tries to get around a wall (requirements §5.3): a CAPTCHA or bot wall
parks the job, an expired session parks it with "sign in again", and a LinkedIn
warning or restriction page pauses every module that uses the account.

A CAPTCHA on a sign-in or create-account form (the page has a password field, or the
widget is named for a login or sign-up) is told apart: its park detail starts with
:data:`FORM_CAPTCHA_PREFIX`. Such a site shows the check to every visitor who signs
in, so resting never clears it; the engine skips the job instead of retrying it
(requirements §12, 20 December 2026).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit

from snoozehire.contracts.errors import AccountHealthWarning, Blocked, BudgetExceeded, Parked
from snoozehire.contracts.jobs import ParkReason
from snoozehire.contracts.policy import BudgetKind

__all__ = [
    "FORM_CAPTCHA_PREFIX",
    "PageMarkers",
    "WallKind",
    "WallSignal",
    "detect_wall",
    "is_form_captcha_detail",
    "raise_for_wall",
]

FORM_CAPTCHA_PREFIX = "sign-in form: "
"""Starts the park detail of a CAPTCHA met on a sign-in or create-account form (the
engine's own text, never a model's: a model's report starts with its own label)."""

_FORM_WIDGET = re.compile(r"log_?in|sign_?(in|up)|regist", re.IGNORECASE)
"""A CAPTCHA widget named for a login or sign-up form (seen live on ADP:
``recruitment_login_recaptcha``)."""

_WIDGET_DETAIL = "visible challenge: "


def is_form_captcha_detail(detail: str) -> bool:
    """True for the park detail of a CAPTCHA on a sign-in or create-account form,
    including one parked before :data:`FORM_CAPTCHA_PREFIX` existed whose widget is
    named for a login or sign-up (``visible challenge: recruitment_login_recaptcha``)."""
    if detail.startswith(FORM_CAPTCHA_PREFIX):
        return True
    return detail.startswith(_WIDGET_DETAIL) and bool(
        _FORM_WIDGET.search(detail.removeprefix(_WIDGET_DETAIL))
    )


class WallKind(StrEnum):
    """What kind of wall a page is."""

    CAPTCHA = "captcha"
    BOT_WALL = "bot_wall"
    SIGN_IN = "sign_in"
    ACCOUNT_WARNING = "account_warning"
    DAILY_LIMIT = "daily_limit"
    """The site's own daily application limit is reached (Naukri): wait for tomorrow."""


@dataclass(frozen=True, slots=True)
class PageMarkers:
    """DOM facts gathered in the page by the engine's own snapshot script."""

    captcha_widget: bool = False
    """A visible, interactive CAPTCHA (not an invisible badge)."""
    password_field: bool = False
    widgets: tuple[str, ...] = field(default_factory=tuple[str, ...])


@dataclass(frozen=True, slots=True)
class WallSignal:
    """A detected wall and why."""

    kind: WallKind
    detail: str
    on_form: bool = False
    """A CAPTCHA on a sign-in or create-account form (see the module docstring)."""


_CAPTCHA_TEXT = re.compile(
    r"\b(i'?m not a robot|verify (that )?you are (a )?human|are you a robot|press (and|&) hold|"
    r"slide to (verify|continue)|complete the (security )?(check|challenge)|solve (the|this) "
    r"(puzzle|captcha)|captcha)\b",
    re.IGNORECASE,
)
_BOT_WALL_TEXT = re.compile(
    r"\b(access denied|unusual traffic|request (was )?blocked|checking (if the site connection "
    r"is secure|your browser)|just a moment\.{0,3}|attention required|pardon our interruption|"
    r"you have been blocked|too many requests|automated (access|queries)|bot detected|"
    r"403 forbidden|error 1020)\b",
    re.IGNORECASE,
)
_LINKEDIN_WARNING_TEXT = re.compile(
    r"\b(unusual activity|temporarily restricted|account (has been |is )?(temporarily )?"
    r"(restricted|limited|suspended)|we'?ve restricted|verify your identity|security "
    r"verification|let'?s do a quick security check|confirm (it'?s|that it'?s) you|"
    r"your account is (temporarily )?(restricted|locked)|automated activity)\b",
    re.IGNORECASE,
)
_LINKEDIN_SIGN_IN_TEXT = re.compile(
    r"\b(sign in to (linkedin|continue|view)|join linkedin|welcome back|new to linkedin\?)",
    re.IGNORECASE,
)
_NAUKRI_QUOTA_TEXT = re.compile(
    r"\b(daily quota of jobs exceeded|your daily quota has (been )?(expired|exceeded)|"
    r"daily (apply|application) limit (has been |is )?(reached|exceeded))",
    re.IGNORECASE,
)
"""Naukri's daily limit (seen in open-source Naukri tools; the site allows 50 a day)."""
_NAUKRI_WARNING_TEXT = re.compile(
    r"\b(unusual activity|suspicious activity|your (account|profile) (has been|is) "
    r"(temporarily )?(blocked|suspended|restricted|locked)|temporarily blocked)\b",
    re.IGNORECASE,
)
_LINKEDIN_WARNING_PATHS = ("/checkpoint/", "/challenge", "/restricted")
_LINKEDIN_SIGN_IN_PATHS = ("/login", "/uas/login", "/authwall", "/signup", "/uas/authenticate")

_SHORT_PAGE = 2_500


def detect_wall(
    url: str,
    text: str,
    *,
    status: int | None = None,
    markers: PageMarkers | None = None,
    linkedin: bool = False,
    naukri: bool = False,
) -> WallSignal | None:
    """Classify the page as a wall, or return None for an ordinary page."""
    markers = markers or PageMarkers()
    path = urlsplit(url).path.lower()
    flat = " ".join(text.split())
    short = len(flat) <= _SHORT_PAGE
    if naukri:
        match = _NAUKRI_QUOTA_TEXT.search(flat)
        if match:
            return WallSignal(WallKind.DAILY_LIMIT, match.group(0))
        match = _NAUKRI_WARNING_TEXT.search(flat)
        if match and short:
            return WallSignal(WallKind.ACCOUNT_WARNING, match.group(0))
    if linkedin:
        if any(path.startswith(p) or p in path for p in _LINKEDIN_WARNING_PATHS):
            return WallSignal(WallKind.ACCOUNT_WARNING, f"warning page {path}")
        match = _LINKEDIN_WARNING_TEXT.search(flat)
        if match and short:
            return WallSignal(WallKind.ACCOUNT_WARNING, match.group(0))
        if any(path.startswith(p) for p in _LINKEDIN_SIGN_IN_PATHS):
            return WallSignal(WallKind.SIGN_IN, f"sign-in page {path}")
        if short and markers.password_field and _LINKEDIN_SIGN_IN_TEXT.search(flat):
            return WallSignal(WallKind.SIGN_IN, "LinkedIn sign-in form")
    on_form = markers.password_field or any(_FORM_WIDGET.search(w) for w in markers.widgets)
    if markers.captcha_widget:
        widget = ", ".join(markers.widgets) or "captcha"
        return WallSignal(WallKind.CAPTCHA, f"{_WIDGET_DETAIL}{widget}", on_form=on_form)
    if short:
        match = _CAPTCHA_TEXT.search(flat)
        if match:
            return WallSignal(WallKind.CAPTCHA, match.group(0), on_form=on_form)
    if status in {403, 429}:
        return WallSignal(WallKind.BOT_WALL, f"HTTP {status}")
    if short:
        match = _BOT_WALL_TEXT.search(flat)
        if match:
            return WallSignal(WallKind.BOT_WALL, match.group(0))
    return None


BOT_WALL_HOSTS = ("perfdrive.com",)
"""Domains that only serve a bot check (Radware's ``validate.perfdrive.com``, seen live):
an apply link that lands there met a bot wall, not another employer's site."""


def is_bot_wall_host(host: str) -> bool:
    """True when ``host`` is (a subdomain of) one of :data:`BOT_WALL_HOSTS`."""
    host = host.lower().rstrip(".")
    return any(host == wall or host.endswith(f".{wall}") for wall in BOT_WALL_HOSTS)


def raise_for_wall(signal: WallSignal | None, *, source: str) -> None:
    """Raise the matching park/pause error for ``signal`` (no-op for None)."""
    if signal is None:
        return
    if signal.kind is WallKind.CAPTCHA and signal.on_form:
        raise Blocked(
            ParkReason.CAPTCHA,
            f"{FORM_CAPTCHA_PREFIX}{signal.detail}",
            action="none: the engine skips the job (the site asks every visitor at sign-in)",
        )
    if signal.kind is WallKind.CAPTCHA:
        raise Blocked(
            ParkReason.CAPTCHA,
            signal.detail,
            action="none: the engine retries after a rest, then skips the job",
        )
    if signal.kind is WallKind.BOT_WALL:
        raise Blocked(
            ParkReason.BOT_WALL,
            signal.detail,
            action="none: the engine retries after a rest, then skips the job",
        )
    if signal.kind is WallKind.SIGN_IN:
        raise Parked(ParkReason.SIGN_IN_REQUIRED, signal.detail, action="sign in again")
    if signal.kind is WallKind.DAILY_LIMIT:
        kind = BudgetKind.NAUKRI_APPLICATIONS_PER_DAY
        raise BudgetExceeded(kind, limit=0.0, used=0.0, detail=f"{source}: {signal.detail}")
    raise AccountHealthWarning(source, signal.detail)
