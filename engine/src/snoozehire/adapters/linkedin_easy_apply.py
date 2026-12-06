"""Tier-1 adapter for LinkedIn Easy Apply (A3, A5, A6, A7, S1, S7, ADR-0005 decision 5).

Flow: the job page's "Easy Apply" button opens a modal (a top-layer dialog) with steps:
contact info, resume, additional questions, "Review your application", then "Submit
application". LinkedIn may first show its "Job search safety reminder", passed with
"Continue applying". Every navigation and click happens through the gated session, so each
one is charged to the member's shared LinkedIn budget and paced (S1); warning pages
pause every module (S7). The "Follow <company>" box on the review step is unticked.

Jobs whose Apply button leads to the company's own site are not Easy Apply: when the
page names that site (the Apply link, or the page's embedded apply data when Apply is a
plain button), :class:`AppliesOffsite` hands the job to the engine to run there (B1);
without it the job parks as ``unknown_portal``.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from typing import ClassVar

from bs4 import BeautifulSoup, Tag

from snoozehire.browser.confirm import detect_confirmation
from snoozehire.contracts.adapters import ApplyContext, ApplyJob, PostingExtra
from snoozehire.contracts.errors import AlreadyApplied
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.tools import ActAction, ActInput
from snoozehire.discovery.sources.linkedin_search import parse_job_page

from .base import AppliesOffsite, MultiStepAdapter, act
from .fields import clean_label
from .forms import (
    Choice,
    FieldKind,
    FormField,
    attr,
    css_for,
    find_button,
    is_hidden,
    parse_fields,
    soup_of,
    text_of,
)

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


_DIALOG = "div[role=dialog], dialog[open], .jobs-easy-apply-modal"
"""The Easy Apply window (a closed <dialog> stays in the page but is not shown)."""
_FOLLOW = "#follow-company-checkbox"
_POLL_S = 0.5

_SAFETY_SCREEN = "[data-sdui-screen*=PreApplySafetyTips]"
_SAFETY_TITLE = re.compile(r"^job search safety reminder$", re.I)
_CONTINUE = re.compile(r"^continue applying$", re.I)


def _reminder(html: str) -> str | None:
    """The "Continue applying" control of LinkedIn's "Job search safety reminder" when
    the page shows it (by its screen name or its title), else None. The control is a
    plain link with no id, so it is found by its role and name."""
    for dialog in soup_of(html).select(_DIALOG):
        heading = dialog.find(["h1", "h2", "h3"])
        if dialog.has_attr("hidden") or not (
            dialog.select_one(_SAFETY_SCREEN) is not None
            or _SAFETY_TITLE.match(text_of(heading if isinstance(heading, Tag) else None))
        ):
            continue
        for tag in dialog.select("a, button, [role=button]"):
            if _CONTINUE.match(text_of(tag)) and not is_hidden(tag):
                role = "link" if tag.name == "a" and attr(tag, "role") != "button" else "button"
                return css_for(tag) or f'role={role}[name="Continue applying"]'
    return None


_QUESTION_BOX = re.compile(r"^easyApplyFieldFocus")


def _as_asked(soup: BeautifulSoup, form_field: FormField) -> FormField:
    """``form_field`` as LinkedIn's late-2026 Easy Apply asks it: each question sits in a
    box (``componentkey="easyApplyFieldFocus..."``) whose question, ending in "*" when it
    is required, stands above its controls, and their own labels are empty. Seen live
    (2026-12-05), each job set aside as stuck: a required "I consent" box read with no
    label and as optional (never ticked); Yes / No radios read as asking their group's
    name ("radio-group-_r_95_") with the question as both options; a two-line starred
    question read as optional (left unanswered)."""
    tag = soup.select_one(form_field.selector.removeprefix("css="))
    box = tag.find_parent(attrs={"componentkey": _QUESTION_BOX}) if tag is not None else None
    if tag is None or box is None:
        return form_field
    asked = _question_above(box, tag)
    if not asked:
        return form_field
    label = form_field.label
    if form_field.kind is FieldKind.CHECKBOX and not label:
        label = _beside(tag) or clean_label(asked)
    elif not label or label == form_field.name:
        label = clean_label(asked)
    options = form_field.options
    if form_field.kind is FieldKind.RADIO and len({c.label for c in options}) == 1 < len(options):
        options = tuple(replace(c, label=_beside_choice(soup, c) or c.label) for c in options)
    return replace(
        form_field,
        label=label,
        required=form_field.required or asked.endswith("*"),
        options=options,
    )


def _question_above(box: Tag, tag: Tag) -> str:
    """The text just above ``tag``'s controls in its question box ('' when none)."""
    node: Tag = tag
    while isinstance(node.parent, Tag) and node.parent is not box:
        node = node.parent
    for sibling in node.find_previous_siblings():
        text = text_of(sibling)
        if text:
            return text
    return ""


def _beside(tag: Tag) -> str:
    """The text next to a box or radio: from the smallest container holding it and no
    other field ('' when there is none)."""
    node = tag.parent
    for _ in range(4):
        if not isinstance(node, Tag) or len(node.select("input, select, textarea")) > 1:
            return ""
        text = text_of(node)
        if text:
            return text
        node = node.parent
    return ""


def _beside_choice(soup: BeautifulSoup, choice: Choice) -> str:
    tag = soup.select_one(choice.selector.removeprefix("css=")) if choice.selector else None
    return _beside(tag) if tag is not None else ""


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
        if _reminder(html) is not None:
            return await self._past_reminder(ctx)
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
            details = parse_job_page(html, _job_id(ctx.job))
            if details.apply_url:
                raise AppliesOffsite(details.apply_url)
            if details.closed:
                # Seen live: a closed posting was parked as applying on an external site.
                return ParkInfo(
                    reason=ParkReason.OTHER,
                    detail="LinkedIn shows the job as no longer accepting applications",
                    action="nothing to do: the posting is closed (BF1)",
                    step="route",
                )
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
        return await self._past_reminder(ctx)

    async def _past_reminder(self, ctx: ApplyContext) -> ParkInfo | None:
        """Press "Continue applying" on LinkedIn's "Job search safety reminder" once it
        shows; return as soon as another dialog (the application) shows, or after
        :attr:`load_wait_s`. Seen live (2026-12-05): "Easy Apply" opened the reminder
        ("Review job post" / "Continue applying") instead of the application; it was
        taken for the application, which had no fields and no Next, and the job was set
        aside as a broken selector. "Continue applying" only opens the application (the
        gate classifies it as an ordinary control)."""
        waited = 0.0
        while True:
            html = await ctx.session.html()
            target = _reminder(html)
            if target is not None:
                output = await act(ctx, ActInput(target=target, action=ActAction.CLICK))
                if output.ok:
                    return None
                return ParkInfo(
                    reason=ParkReason.SELECTOR_BROKEN,
                    detail=f"LinkedIn's job search safety reminder did not close: {output.detail}"[
                        :300
                    ],
                    step="open",
                )
            dialog = soup_of(html).select_one(_DIALOG)
            if (dialog is not None and not dialog.has_attr("hidden")) or waited >= self.load_wait_s:
                return None
            await asyncio.sleep(_POLL_S)
            waited += _POLL_S

    async def fields(self, ctx: ApplyContext, html: str) -> list[FormField]:
        """The current modal step's fields (the Follow box is handled separately), as
        each question asks them (:func:`_as_asked`)."""
        del ctx
        soup = soup_of(html)
        return [
            _as_asked(soup, f)
            for f in parse_fields(html, scope=_DIALOG)
            if f.selector != f"css={_FOLLOW}"
        ]

    async def before_step(self, ctx: ApplyContext, html: str) -> ParkInfo | None:
        """Untick "Follow <company>" on the review step."""
        follow = soup_of(html).select_one(_FOLLOW)
        if follow is not None and follow.has_attr("checked"):
            await act(ctx, ActInput(target=f"css={_FOLLOW}", action=ActAction.UNCHECK))
        return None
