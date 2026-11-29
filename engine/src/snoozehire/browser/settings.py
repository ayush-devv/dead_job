"""Browser runtime settings (ADR-0005, S1, BF2, BF3, PV6).

These settings live in the browser module because the shared config contract has no
``browser`` section yet (requested through ``contractChangeRequests``). Every default is
the safe one: **real (non-loopback) sites are unreachable unless** :attr:`BrowserSettings.live`
is set, so nothing in a development checkout or a test can touch a real portal or
LinkedIn by accident (BUILD_BRIEF rule 2).
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["BrowserMode", "BrowserSettings"]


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
    headless: bool = Field(default=False, description="Laptop mode runs headed (ADR-0005).")
    live: bool = Field(
        default=False,
        description="Allow real (non-loopback) hosts. Off by default; live runs set it on.",
    )
    allow_step_advance_submit: bool = Field(
        default=True,
        description=(
            "Let act press a type=submit control that is clearly a step button ('Next', "
            "'Continue', 'Save and continue') outside a review step. The BF2 backstop still "
            "runs after it. False applies ADR-0005's type=submit rule literally."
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
    dry_run_blocks_writes: bool = Field(
        default=True,
        description=(
            "In a dry run (H4), abort every non-GET request outside an act, and every form "
            "post (non-GET navigation) except from a plain step button ('Next', "
            "'Continue'). A control the gate missed then cannot submit during a dry run; a "
            "flow that posts its steps from other controls stops early instead."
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
