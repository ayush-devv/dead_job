"""Tier-1 adapter for Lever (``jobs.lever.co/<company>/<id>``) (B1, A5, X2, X4).

Lever needs no account: "Apply for this job" opens a one-page form at ``.../apply``.
The resume goes first (Lever parses it and pre-fills fields), then every field is
answered again from the member's saved answers, so a pre-fill never wins over the
truth. The visible "Submit application" button is the submit control; the hidden
hCaptcha proxy button is ignored. Success is ``/thanks`` with "Application submitted!".
"""

from __future__ import annotations

import re
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

from snoozehire.contracts.adapters import ApplyContext
from snoozehire.contracts.jobs import ParkInfo, PortalKind

from .base import BaseFormAdapter
from .forms import FieldKind, FormField, attr, parse_fields, soup_of, text_of

__all__ = ["LeverAdapter"]

_APPLY_LINK = re.compile(r"apply for this job|apply now|^apply$", re.I)


class LeverAdapter(BaseFormAdapter):
    """The ``lever`` adapter."""

    adapter_name: ClassVar[str] = "lever"
    portal_kind: ClassVar[PortalKind] = PortalKind.LEVER
    host_patterns: ClassVar[tuple[str, ...]] = (r"(^|\.)lever\.co$",)
    html_markers: ClassVar[tuple[str, ...]] = ("lever-jobs", "postings-btn", "lever.co")
    form_scope: ClassVar[str | None] = (
        "#application-form, form.application-form, form[action$='/apply']"
    )
    submit_selectors: ClassVar[tuple[str, ...]] = ("#btn-submit", "button[data-qa=btn-submit]")

    async def prepare(self, ctx: ApplyContext) -> ParkInfo | None:
        """Open the ``/apply`` form from the posting page when needed."""
        url = await ctx.session.current_url()
        if "apply" in urlsplit(url).path.lower():
            return None
        soup = soup_of(await ctx.session.html())
        for link in soup.select("a[href]"):
            if _APPLY_LINK.search(text_of(link)):
                await ctx.session.goto(urljoin(url, attr(link, "href")))
                return None
        return None

    async def fields(self, ctx: ApplyContext, html: str) -> list[FormField]:
        """Resume first, then everything else, in page order."""
        del ctx
        fields = parse_fields(html, scope=self.form_scope)
        return sorted(fields, key=lambda f: f.kind is not FieldKind.FILE)
