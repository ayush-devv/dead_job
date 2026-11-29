"""Tier-1 adapter for Ashby (``jobs.ashbyhq.com/<org>/<id>/application``) (B1, A5, B6, K5).

One page, no account: name, email, resume, custom questions (yes/no questions are
button pairs), invisible reCAPTCHA, "Submit Application". Some networks block Ashby's
direct-to-storage resume upload (K5); when the page reports a failed upload the job is
parked as ``upload_blocked`` instead of being submitted without a resume.
"""

from __future__ import annotations

import re
from typing import ClassVar
from urllib.parse import urlsplit

from bs4 import Tag

from snoozehire.contracts.adapters import ApplyContext, FillReport
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind

from .base import BaseFormAdapter
from .fields import clean_label
from .forms import (
    Choice,
    FieldKind,
    FormField,
    attr,
    css_for,
    is_hidden,
    parse_fields,
    soup_of,
    text_of,
)

__all__ = ["AshbyAdapter"]

_UPLOAD_FAILED = re.compile(r"failed to upload|upload failed|could not upload", re.I)
_ENTRY = "div.ashby-application-form-field-entry, div[class*='_fieldEntry']"


class AshbyAdapter(BaseFormAdapter):
    """The ``ashby`` adapter."""

    adapter_name: ClassVar[str] = "ashby"
    portal_kind: ClassVar[PortalKind] = PortalKind.ASHBY
    host_patterns: ClassVar[tuple[str, ...]] = (r"(^|\.)ashbyhq\.com$",)
    html_markers: ClassVar[tuple[str, ...]] = ("ashby-application-form", "ashbyhq")
    form_scope: ClassVar[str | None] = ".ashby-application-form-container, form"
    submit_selectors: ClassVar[tuple[str, ...]] = ("button.ashby-application-form-submit-button",)

    async def prepare(self, ctx: ApplyContext) -> ParkInfo | None:
        """Open the application tab when the posting page is shown."""
        url = await ctx.session.current_url()
        if not urlsplit(url).path.rstrip("/").endswith("application") and "ashbyhq" in url:
            await ctx.session.goto(url.rstrip("/") + "/application")
        return None

    async def fields(self, ctx: ApplyContext, html: str) -> list[FormField]:
        """Inputs plus yes/no button pairs, which Ashby uses instead of radios."""
        del ctx
        fields = parse_fields(html, scope=self.form_scope)
        soup = soup_of(html)
        for entry in soup.select(_ENTRY):
            if is_hidden(entry):
                continue
            buttons = [b for b in entry.select("button") if text_of(b).lower() in {"yes", "no"}]
            if len(buttons) != 2:
                continue
            label_tag = entry.find("label")
            label = clean_label(
                text_of(label_tag) if isinstance(label_tag, Tag) else attr(entry, "data-field-path")
            )
            entry_css = (
                css_for(entry).removeprefix("css=")
                or f'div[data-field-path="{attr(entry, "data-field-path")}"]'
            )
            choices = tuple(
                Choice(
                    label=text_of(b),
                    value=text_of(b).lower(),
                    selector=f"css={entry_css} button:nth-of-type({i + 1})",
                )
                for i, b in enumerate(buttons)
            )
            fields.append(
                FormField(
                    kind=FieldKind.RADIO,
                    label=label,
                    selector=choices[0].selector,
                    required=label_tag is not None and text_of(label_tag).strip().endswith("*"),
                    options=choices,
                )
            )
        return fields

    async def fill(self, ctx: ApplyContext) -> FillReport:
        """Fill, then park when the resume upload failed (K5, B6)."""
        report = await super().fill(ctx)
        if report.park is None and _UPLOAD_FAILED.search(
            text_of(soup_of(await ctx.session.html()).body)
        ):
            return FillReport(
                fields_filled=report.fields_filled,
                park=ParkInfo(
                    reason=ParkReason.UPLOAD_BLOCKED,
                    detail="the portal reported a failed resume upload",
                    action="switch networks or upload by hand, then resume",
                    step="fill",
                ),
            )
        return report
