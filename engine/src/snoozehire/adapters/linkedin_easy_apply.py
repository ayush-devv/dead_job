"""Tier-1 adapter for LinkedIn Easy Apply (A3, A5, A6, A7, S1, S7, ADR-0005 decision 5).

Flow: the job page's "Easy Apply" button opens a modal (a top-layer dialog) with steps:
contact info, resume, additional questions, "Review your application", then "Submit
application". Every navigation and click happens through the gated session, so each
one is charged to the member's shared LinkedIn budget and paced (S1); warning pages
pause every module (S7). The "Follow <company>" box on the review step is unticked.

Jobs whose Apply button leads to the company's own site are not Easy Apply: when the
page names that site (the Apply link, or the page's embedded apply data when Apply is a
plain button), :class:`AppliesOffsite` hands the job to the engine to run there (B1);
without it the job parks as ``unknown_portal``.
"""

from __future__ import annotations

import re
from typing import ClassVar

from snoozehire.browser.confirm import detect_confirmation
from snoozehire.contracts.adapters import ApplyContext, ApplyJob, PostingExtra
from snoozehire.contracts.errors import AlreadyApplied
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.tools import ActAction, ActInput
from snoozehire.discovery.sources.linkedin_search import parse_job_page

from .base import AppliesOffsite, MultiStepAdapter, act
from .forms import FormField, find_button, parse_fields, soup_of, text_of

__all__ = ["LinkedInEasyApplyAdapter"]

_EASY_APPLY = re.compile(r"^easy apply\b", re.I)
_JOB_ID = re.compile(r"/jobs/view/(?:[^/?#]*?-)?(\d{6,})|[?&]currentJobId=(\d{6,})")


def _job_id(job: ApplyJob) -> str | None:
    """The LinkedIn job ID: stored by discovery, else read from the job's URL."""
    stored = job.posting.extras.get(PostingExtra.LINKEDIN_JOB_ID)
    if stored:
        return stored
    match = _JOB_ID.search(job.apply_url)
    return (match.group(1) or match.group(2)) if match else None


_DIALOG = "div[role=dialog], dialog, .jobs-easy-apply-modal"
_FOLLOW = "#follow-company-checkbox"


class LinkedInEasyApplyAdapter(MultiStepAdapter):
    """The ``linkedin_easy_apply`` adapter."""

    adapter_name: ClassVar[str] = "linkedin_easy_apply"
    portal_kind: ClassVar[PortalKind] = PortalKind.LINKEDIN
    host_patterns: ClassVar[tuple[str, ...]] = ()
    url_patterns: ClassVar[tuple[str, ...]] = (
        r"^https?://(www\.)?linkedin\.com/jobs/(view|collections|search)",
        r"linkedin\.com/.*[?&]currentJobId=\d+",
    )
    html_markers: ClassVar[tuple[str, ...]] = ("jobs-easy-apply", "jobs-apply-button")
    form_scope: ClassVar[str | None] = _DIALOG
    next_selectors: ClassVar[tuple[str, ...]] = (
        "button[aria-label='Continue to next step']",
        "button[aria-label='Review your application']",
    )
    submit_selectors: ClassVar[tuple[str, ...]] = ("button[aria-label='Submit application']",)
    max_steps: ClassVar[int] = 8

    async def prepare(self, ctx: ApplyContext) -> ParkInfo | None:
        """Open the Easy Apply modal; park for external apply or an old application."""
        html = await ctx.session.html()
        soup = soup_of(html)
        dialog = soup.select_one(_DIALOG)
        if dialog is not None and not dialog.has_attr("hidden"):
            return None
        target = find_button(html, _EASY_APPLY)
        if target is None:
            text = text_of(soup.body)
            if detect_confirmation(await ctx.session.current_url(), text, portal=self.portal):
                msg = (
                    "already applied: LinkedIn shows the application as submitted "
                    "(applied outside SnoozeHire)"
                )
                raise AlreadyApplied(msg)
            offsite = parse_job_page(html, _job_id(ctx.job)).apply_url
            if offsite:
                raise AppliesOffsite(offsite)
            return ParkInfo(
                reason=ParkReason.UNKNOWN_PORTAL,
                detail="no Easy Apply button: the job applies on an external site",
                step="route",
            )
        output = await act(ctx, ActInput(target=target, action=ActAction.CLICK))
        if not output.ok:
            return ParkInfo(
                reason=ParkReason.SELECTOR_BROKEN, detail=output.detail[:300], step="open"
            )
        return None

    async def fields(self, ctx: ApplyContext, html: str) -> list[FormField]:
        """The current modal step's fields (the Follow box is handled separately)."""
        del ctx
        return [f for f in parse_fields(html, scope=_DIALOG) if f.selector != f"css={_FOLLOW}"]

    async def before_step(self, ctx: ApplyContext, html: str) -> ParkInfo | None:
        """Untick "Follow <company>" on the review step."""
        follow = soup_of(html).select_one(_FOLLOW)
        if follow is not None and follow.has_attr("checked"):
            await act(ctx, ActInput(target=f"css={_FOLLOW}", action=ActAction.UNCHECK))
        return None
