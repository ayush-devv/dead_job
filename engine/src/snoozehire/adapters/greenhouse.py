"""Tier-1 adapter for Greenhouse hosted job boards (B1, A5, X2, X4).

Greenhouse boards (``boards.greenhouse.io``, ``job-boards.greenhouse.io``, ``?gh_jid=``)
are usually one page with no account: name, email, phone, resume upload, custom
questions and voluntary EEO questions, then "Submit Application". An invisible
reCAPTCHA badge is normal; a visible challenge parks the job (BF5).

Some boards then ask to confirm the e-mail address (seen live): the first press of
Submit only mails the member a security code ("A verification code was sent to ...
enter the 8-character code"), shown as one box per character. The press is held
(:class:`~snoozehire.browser.services.HoldsSubmit`), the code is read from the
member's mailbox and entered (``fill_otp``; never seen by anyone), and Submit is
pressed again as part of the same held press, which is recorded once (BF2, R1).
"""

from __future__ import annotations

from typing import ClassVar

from snoozehire.browser.services import HoldsSubmit, is_held
from snoozehire.contracts.adapters import ApplyContext, ApplyOutcome
from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.tools import (
    FillOtpInput,
    FillOtpStatus,
    OtpChannel,
    OtpKind,
    SubmitApplicationInput,
)

from .base import BaseFormAdapter, outcome_from_submit
from .forms import is_hidden, soup_of

__all__ = ["GreenhouseAdapter"]

_CODE_BOX = "#security-input-0"
"""The first box of Greenhouse's e-mailed security code (one box per character)."""


class GreenhouseAdapter(BaseFormAdapter):
    """The ``greenhouse`` adapter."""

    adapter_name: ClassVar[str] = "greenhouse"
    portal_kind: ClassVar[PortalKind] = PortalKind.GREENHOUSE
    host_patterns: ClassVar[tuple[str, ...]] = (r"(^|\.)greenhouse\.io$", r"(^|\.)grnh\.se$")
    url_patterns: ClassVar[tuple[str, ...]] = (r"[?&]gh_jid=\d+",)
    html_markers: ClassVar[tuple[str, ...]] = ("greenhouse.io", 'id="application_form"', "grnhse")
    form_scope: ClassVar[str | None] = (
        "#application_form, #application-form, form[action*='applications']"
    )
    submit_selectors: ClassVar[tuple[str, ...]] = (
        "#submit_app",
        "#application_form button[type=submit]",
        "#application-form button[type=submit]",
    )

    async def submit(self, ctx: ApplyContext) -> ApplyOutcome:
        """Press Submit, held; enter the e-mailed security code if the board asks for one,
        then press Submit again and record the outcome once."""
        session = ctx.session
        target = await self.submit_target(ctx)
        if target is None or not isinstance(session, HoldsSubmit):
            return await super().submit(ctx)
        pressed = await session.begin_submit(SubmitApplicationInput(target=target))
        if not is_held(pressed):
            return outcome_from_submit(pressed)
        try:
            again = await self._enter_security_code(ctx)
        except Exception:  # after the press: settle, never park (BF2, R1)
            again = None
        return outcome_from_submit(await session.settle_submit(press=again))

    async def _enter_security_code(self, ctx: ApplyContext) -> str | None:
        """The Submit to press again once the security code is entered, or None when the
        board asks for no code (or it could not be entered: the outcome stays unknown)."""
        soup = soup_of(await ctx.session.html())
        box = soup.select_one(_CODE_BOX)
        if box is None or is_hidden(box):
            return None
        filled = await ctx.session.fill_otp(
            FillOtpInput(target=f"css={_CODE_BOX}", kind=OtpKind.CODE, channel=OtpChannel.EMAIL)
        )
        if filled.status is not FillOtpStatus.FILLED:
            return None
        return await self.submit_target(ctx)
