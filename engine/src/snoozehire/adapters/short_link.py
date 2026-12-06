"""LinkedIn short links (``lnkd.in``): the job moves to the link's target (B1, ADR-0005).

A post's apply link is often a ``lnkd.in`` short link. It opens LinkedIn's "This link
will take you to a page that's not on LinkedIn" page, whose one link is the target. Seen
live: a tier-2 run pressed that link, the gate refused it (not pinned), and the job
parked ``low_confidence`` and was retried day after day, for the employer's own site
(``www.rubrik.com`` for Rubrik) as for a third-party blog post (``csestudy247.com`` for
a Barclays job).

The target is read from LinkedIn's own page, never from a model (S3):

* on the employer's own domain (:func:`~snoozehire.browser.hosts.named_for`), on a
  hiring platform's tenant, or on a site the member allowed for this job: the job moves
  there (:class:`AppliesOffsite`, like LinkedIn's "Apply on company website");
* anything else is a third-party site: the job parks ``site_not_allowed`` naming it
  (the member may still allow it), never an engine fault that is retried.
"""

from __future__ import annotations

from typing import ClassVar

from snoozehire.browser.hosts import host_matches, host_of, named_for, on_job_platform
from snoozehire.contracts.adapters import ApplyContext, FillReport
from snoozehire.contracts.jobs import ParkInfo, ParkReason

from .base import AppliesOffsite, BaseFormAdapter
from .forms import attr, soup_of

__all__ = ["ShortLinkAdapter"]

_TARGET = "a[data-tracking-control-name=external_url_click][href]"
"""The target link on LinkedIn's "not on LinkedIn" page (seen live)."""


class ShortLinkAdapter(BaseFormAdapter):
    """The ``short_link`` adapter: it never fills anything, it moves or parks the job."""

    adapter_name: ClassVar[str] = "short_link"
    host_patterns: ClassVar[tuple[str, ...]] = (r"^lnkd\.in$",)

    async def fill(self, ctx: ApplyContext) -> FillReport:
        """Move the job to the short link's target, or park naming a third-party one."""
        tag = soup_of(await ctx.session.html()).select_one(_TARGET)
        url = attr(tag, "href") if tag is not None else ""
        host = host_of(url) if url.lower().startswith(("http://", "https://")) else ""
        if not host:
            return FillReport(
                park=ParkInfo(
                    reason=ParkReason.SELECTOR_BROKEN,
                    detail="the lnkd.in page shows no target link",
                    step="route",
                )
            )
        job = ctx.job
        if (
            named_for(host, job.posting.company)
            or on_job_platform(host)
            or any(host_matches(host, allowed) for allowed in job.approved_hosts)
        ):
            raise AppliesOffsite(url)
        return FillReport(
            park=ParkInfo(
                reason=ParkReason.SITE_NOT_ALLOWED,
                detail=(
                    f"The posting links to {host}, a third-party site, not "
                    f"{job.posting.company}'s own. Allow it only if it belongs to this employer."
                ),
                action="apply on the employer's own site by hand, or allow the site",
                step="apply",
                host=host,
            )
        )
