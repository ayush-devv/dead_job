"""Browser runtime settings (ADR-0005, S1, BF2, BF3, PV6).

These settings live in the browser module because the shared config contract has no
``browser`` section yet (requested through ``contractChangeRequests``). Every default is
the safe one: **real (non-loopback) sites are unreachable unless** :attr:`BrowserSettings.live`
is set, so nothing in a development checkout or a test can touch a real portal or
LinkedIn by accident (BUILD_BRIEF rule 2).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "HANDOFF_WAIT_ENV",
    "HEADLESS_ENV",
    "LIVE_ENV",
    "BrowserMode",
    "BrowserSettings",
    "handoff_wait_from_env",
    "headless_from_env",
    "live_from_env",
]

HEADLESS_ENV = "SNOOZEHIRE_BROWSER_HEADLESS"
"""``1`` runs the engine's own browser in the background (no window; Chromium's new
headless mode, the full browser). ``console serve --headless`` sets it on a laptop. The
sign-in window the member types in is always visible."""

LIVE_ENV = "SNOOZEHIRE_BROWSER_LIVE"
"""The production switch for :attr:`BrowserSettings.live`: ``1`` lets the running engine
reach real sites (the server's compose file sets it; ``console serve --live`` sets it on a
laptop). Unset or ``0`` keeps every real host unreachable."""

_LIVE_ON = frozenset({"1", "true", "yes", "on"})
_LIVE_OFF = frozenset({"", "0", "false", "no", "off"})


def live_from_env(env: Mapping[str, str]) -> bool:
    """Read :data:`LIVE_ENV`. Off unless it is ``1``/``true``/``yes``/``on``; any other
    value is an error, so a typo never leaves the engine on a setting nobody chose."""
    raw = env.get(LIVE_ENV, "").strip().lower()
    if raw in _LIVE_ON:
        return True
    if raw in _LIVE_OFF:
        return False
    msg = f"{LIVE_ENV} must be 1 (real sites) or 0 (test sites only), not {raw!r}"
    raise ValueError(msg)


def headless_from_env(env: Mapping[str, str]) -> bool:
    """Read :data:`HEADLESS_ENV`: off (a visible window, ADR-0005) unless it is
    ``1``/``true``/``yes``/``on``; any other value is an error."""
    raw = env.get(HEADLESS_ENV, "").strip().lower()
    if raw in _LIVE_ON:
        return True
    if raw in _LIVE_OFF:
        return False
    msg = f"{HEADLESS_ENV} must be 1 (background) or 0 (visible window), not {raw!r}"
    raise ValueError(msg)


HANDOFF_WAIT_ENV = "SNOOZEHIRE_HANDOFF_WAIT_SECONDS"
"""Seconds to wait for the member to solve a CAPTCHA or bot check in the visible window
(:attr:`BrowserSettings.handoff_wait_seconds`, 0-540). Unset keeps the default."""


def handoff_wait_from_env(env: Mapping[str, str]) -> int | None:
    """Read :data:`HANDOFF_WAIT_ENV`: None when unset; a whole number 0-540 otherwise,
    and any other value is an error."""
    raw = env.get(HANDOFF_WAIT_ENV, "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) > 540:
        msg = f"{HANDOFF_WAIT_ENV} must be a whole number of seconds from 0 to 540, not {raw!r}"
        raise ValueError(msg)
    return int(raw)


class BrowserMode(StrEnum):
    """How the engine gets its Chromium (ADR-0005 decision 1, ADR-0011)."""

    CDP = "cdp"
    """Attach over CDP to the member's worker Chromium (server mode)."""
    PERSISTENT = "persistent"
    """Launch a local Chromium with the member's persistent profile (laptop mode)."""
    EPHEMERAL = "ephemeral"
    """Launch a throw-away Chromium (tests and dry runs)."""


class BrowserSettings(BaseModel):
    """Everything the browser runtime and the gated session need to know."""

    model_config = ConfigDict(extra="forbid")

    mode: BrowserMode = BrowserMode.PERSISTENT
    cdp_url: str | None = Field(
        default=None, description="CDP endpoint of the worker browser, e.g. http://worker:9222."
    )
    profile_dir: Path | None = Field(
        default=None, description="Persistent profile directory; None uses <data>/browser/profile."
    )
    headless: bool = Field(
        default=False,
        description=(
            "Laptop mode runs headed by default (ADR-0005); headless runs it in the "
            "background (HEADLESS_ENV). A persistent profile then uses Chromium's new "
            "headless mode (the full browser), not the reduced headless shell."
        ),
    )
    headed_fallback: bool = Field(
        default=True,
        description=(
            "With headless on: a job whose site drops the background browser opens again "
            "in the standard, visible window (the browser is never disguised); the site is "
            "remembered for later jobs, and the browser goes back to the background when "
            "idle. False parks such jobs for the member instead."
        ),
    )
    handoff_wait_seconds: int = Field(
        default=180,
        ge=0,
        le=540,
        description=(
            "In a visible window: when a CAPTCHA, a bot check or a sign-in wall appears, "
            "alert the member and wait this long for them to solve it in the window, then "
            "go on. The engine never solves it. 0 parks the job at once (BF5)."
        ),
    )
    live: bool = Field(
        default=False,
        description="Allow real (non-loopback) hosts. Off by default; live runs set it on.",
    )
    allow_step_advance_submit: bool = Field(
        default=True,
        description=(
            "Let act press a type=submit control whose whole name is a plain forward step "
            "('Next', 'Continue', 'Save and continue') outside a review step; 'Back', 'Edit', "
            "'Upload' or 'Resend code' never qualify. The BF2 backstop still runs after it, "
            "and a dry run never sends the step (H4). False applies ADR-0005's type=submit "
            "rule literally."
        ),
    )
    pin_all_known_ats_hosts: bool = Field(
        default=False,
        description=(
            "Pin the known ATS hosts of every portal, not only the job's own. Off by default: "
            "those hosts are multi-tenant, so a link in untrusted JD or post text could lead "
            "to another company's (or an attacker's) tenant."
        ),
    )
    tenant_path_hosts: dict[str, str] = Field(
        default_factory=dict[str, str],
        description=(
            "Extra multi-tenant hosts whose first path segment names the company, as "
            "host -> portal family (see hosts.PATH_TENANT_HOSTS)."
        ),
    )
    auto_capture_pre_submit_evidence: bool = Field(
        default=True, description="submit_application saves BF3 evidence itself when missing."
    )
    settle_timeout_ms: int = Field(default=3_000, ge=0, le=60_000)
    post_act_grace_ms: int = Field(
        default=400,
        ge=0,
        le=10_000,
        description="Wait after each act so a navigation it started is seen by the backstop.",
    )
    confirmation_wait_ms: int = Field(default=8_000, ge=0, le=120_000)
    render_wait_ms: int = Field(
        default=8_000,
        ge=0,
        le=60_000,
        description=(
            "How long observe waits for a page that shows nothing yet (a script-built page "
            "still hidden while it loads) before answering with an empty snapshot."
        ),
    )
    action_timeout_ms: int = Field(default=10_000, ge=100, le=120_000)
    navigation_timeout_ms: int = Field(default=30_000, ge=100, le=300_000)
    linkedin_hosts: list[str] = Field(
        default_factory=lambda: ["linkedin.com"],
        description="Hosts whose page actions count against the shared LinkedIn budget (S1).",
    )
    linkedin_min_interval_seconds: float = Field(
        default=3.0, ge=0.0, le=120.0, description="Normal pacing between LinkedIn actions."
    )
    extra_known_hosts: dict[str, list[str]] = Field(
        default_factory=dict[str, list[str]],
        description="Extra pinned hosts per portal kind value, e.g. {'workday': ['wd3.example']}.",
    )
    extra_submission_endpoints: list[str] = Field(
        default_factory=list[str],
        description="Extra regexes of submission endpoints blocked while the gate is closed.",
    )
    otp_window_seconds: int = Field(default=300, ge=30, le=900)
    max_text_chars: int = Field(default=200_000, ge=1_000)
    max_stuck_repeats: int = Field(default=2, ge=1, le=10)
    chromium_args: list[str] = Field(default_factory=list[str])
