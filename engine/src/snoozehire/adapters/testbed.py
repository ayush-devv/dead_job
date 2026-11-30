"""Tier-1 adapter for the local "Acme Careers" testbed portal (X4, S3, BF1, BF2, BF5, R1).

A generic multi-step flow: fill each step, enter the emailed OTP through ``fill_otp``
(the code never reaches the model), press Next until a Submit step, then submit
through the gate. The testbed's traps (hidden-submit Next, injection page, CAPTCHA,
bot wall) are handled by the session: backstop, pinning and parking.

A job reached from LinkedIn's off-site "Apply" (B1) lands on the posting page
(``/jobs/<id>``), whose "Apply for this job" is a plain link to ``/jobs/<id>/apply``:
:meth:`LocalTestbedAdapter.prepare` follows that one link first.
"""

from __future__ import annotations

import re
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

from snoozehire.browser.hosts import host_of, is_loopback_host
from snoozehire.contracts.adapters import ApplyContext
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.tools import FillOtpInput, FillOtpStatus

from .base import MultiStepAdapter
from .forms import FieldKind, FormField, attr, parse_fields, soup_of

__all__ = ["LocalTestbedAdapter"]

_OTP_LABEL = re.compile(r"verification code|one[- ]time|\botp\b|passcode|security code", re.I)
_START_PATH = re.compile(r"^/jobs/[^/]+/apply/?$")
"""The posting's "start an application" link."""


class LocalTestbedAdapter(MultiStepAdapter):
    """The ``testbed`` adapter (PortalKind.TESTBED)."""

    adapter_name: ClassVar[str] = "testbed"
    portal_kind: ClassVar[PortalKind] = PortalKind.TESTBED
    host_patterns: ClassVar[tuple[str, ...]] = (r"(^|\.)acme-careers\.(test|localhost)$",)
    html_markers: ClassVar[tuple[str, ...]] = ("Acme Careers",)
    next_pattern: ClassVar[re.Pattern[str]] = re.compile(
        r"^(next|continue|save (and|&) continue|verify( code)?|review|review your application)$",
        re.I,
    )

    def detect(self, url: str, html: str | None = None) -> float:
        """High on the testbed host, or a loopback page that says "Acme Careers"."""
        score = super().detect(url, html)
        if html and "Acme Careers" in html and is_loopback_host(host_of(url)):
            return max(score, 0.9)
        return score

    async def prepare(self, ctx: ApplyContext) -> ParkInfo | None:
        """On the posting page, open the application form (B1). Only the posting's own
        ``a.apply-button`` to ``/jobs/<id>/apply`` on the same origin is followed; any
        other page (a form step, a trap) is left as it is."""
        url = await ctx.session.current_url()
        origin = urlsplit(url).netloc
        for link in soup_of(await ctx.session.html()).select("a.apply-button[href]"):
            target = urljoin(url, attr(link, "href"))
            parts = urlsplit(target)
            if parts.netloc == origin and _START_PATH.match(parts.path):
                await ctx.session.goto(target)
                return None
        return None

    def _otp_field(self, html: str) -> FormField | None:
        for form_field in parse_fields(html):
            if form_field.kind is FieldKind.TEXT and _OTP_LABEL.search(form_field.label):
                return form_field
        return None

    async def fields(self, ctx: ApplyContext, html: str) -> list[FormField]:
        """Every field except the OTP box (filled by the engine itself)."""
        del ctx
        return [f for f in parse_fields(html) if not _OTP_LABEL.search(f.label)]

    async def before_step(self, ctx: ApplyContext, html: str) -> ParkInfo | None:
        """Enter the emailed code when the step asks for one (B4, BF4)."""
        otp = self._otp_field(html)
        if otp is None or otp.value:
            return None
        result = await ctx.session.fill_otp(FillOtpInput(target=otp.selector))
        if result.status is FillOtpStatus.FILLED:
            return None
        return ParkInfo(
            reason=ParkReason.NEEDS_CODE,
            detail=f"verification code not entered ({result.status.value})",
            action="enter the emailed code",
            step="otp",
        )
