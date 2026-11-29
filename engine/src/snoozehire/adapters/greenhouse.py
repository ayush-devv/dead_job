"""Tier-1 adapter for Greenhouse hosted job boards (B1, A5, X2, X4).

Greenhouse boards (``boards.greenhouse.io``, ``job-boards.greenhouse.io``, ``?gh_jid=``)
are usually one page with no account: name, email, phone, resume upload, custom
questions and voluntary EEO questions, then "Submit Application". An invisible
reCAPTCHA badge is normal; a visible challenge parks the job (BF5).
"""

from __future__ import annotations

from typing import ClassVar

from snoozehire.contracts.jobs import PortalKind

from .base import BaseFormAdapter

__all__ = ["GreenhouseAdapter"]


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
