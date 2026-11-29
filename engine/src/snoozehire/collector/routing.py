"""Routing a classified hiring post (D3, D5, X8, E1):

* job link -> an opportunity for the apply pipeline (Easy Apply or a portal);
* "email me" (all QA2 gates passed) -> an ``email`` opportunity for outreach;
* "DM me" / "comment" -> an opportunity parked for the member (D3 ``[A]``);
* hiring and relevant but unclear -> parked as low confidence for review;
* scam flags -> skipped with reason ``scam`` and never acted on (D5);
* a post that merges into an opportunity found through another source never parks or
  skips that opportunity (a stranger's post cannot change a real job);
* not hiring, not an SDE role, or no company -> logged only.

Opportunities are created through :meth:`OpportunityStore.upsert_posting`, so the same
job found again through another source merges into one record (X8). Screening (A4,
LOC1-LOC7) still runs on every new opportunity before anything is sent or submitted.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Location,
    OpportunityStore,
    ParkInfo,
    ParkReason,
    PortalKind,
    ScreenCode,
    ScreeningDecision,
    ScreeningReason,
    SourceKind,
    SourceRef,
    WorkMode,
)
from snoozehire.outreach.addresses import is_free_mail, registrable_domain
from snoozehire.outreach.genuineness import company_from_headline

from .classifier import PostAssessment
from .posts import LinkedInPost
from .rules import CallToAction
from .store import PostDecision, PostRoute

__all__ = ["PORTAL_HOSTS", "PostRouter", "portal_for_url", "posting_from_post"]

PORTAL_HOSTS: dict[str, PortalKind] = {
    "linkedin.com": PortalKind.LINKEDIN,
    "myworkdayjobs.com": PortalKind.WORKDAY,
    "workday.com": PortalKind.WORKDAY,
    "greenhouse.io": PortalKind.GREENHOUSE,
    "lever.co": PortalKind.LEVER,
    "ashbyhq.com": PortalKind.ASHBY,
    "icims.com": PortalKind.ICIMS,
    "smartrecruiters.com": PortalKind.SMARTRECRUITERS,
    "taleo.net": PortalKind.TALEO,
    "workable.com": PortalKind.WORKABLE,
    "naukri.com": PortalKind.NAUKRI,
}

_MERGED_UNCHANGED = "merged into an existing opportunity, left unchanged"

_LINKEDIN_JOB = re.compile(r"/jobs/view/(?:[\w-]*?-)?(\d{6,20})")


def portal_for_url(url: str) -> PortalKind:
    """Guess the application portal from a URL's host (B1); the adapters decide finally."""
    host = (urlsplit(url).hostname or "").lower()
    for suffix, portal in PORTAL_HOSTS.items():
        if host == suffix or host.endswith(f".{suffix}"):
            return portal
    return PortalKind.UNKNOWN


def _route_for(kind: ApplyRouteKind, url: str | None) -> ApplyRoute:
    if kind is ApplyRouteKind.EXTERNAL_PORTAL and url:
        portal = portal_for_url(url)
        if portal is PortalKind.LINKEDIN:
            return ApplyRoute(kind=ApplyRouteKind.LINKEDIN_EASY_APPLY, url=url, portal=portal)
        return ApplyRoute(kind=kind, url=url, portal=portal)
    return ApplyRoute(kind=kind, url=url)


def posting_from_post(
    post: LinkedInPost,
    assessment: PostAssessment,
    *,
    company: str,
    kind: ApplyRouteKind,
    url: str | None,
) -> JobPosting:
    """Normalise a hiring post into a :class:`JobPosting` (X1). The post text is the JD."""
    model = assessment.model
    title = (model.role_title if model and model.role_title else "Software Engineer").strip()
    locations = [
        Location(raw=raw.strip(), remote=raw.strip().lower() in {"remote", "anywhere"})
        for raw in (model.locations if model else [])
        if raw.strip()
    ]
    refs = [
        SourceRef(
            source=SourceKind.LINKEDIN_POST,
            source_job_id=post.post_id,
            url=post.url,
        )
    ]
    if url:
        job = _LINKEDIN_JOB.search(urlsplit(url).path)
        if job and portal_for_url(url) is PortalKind.LINKEDIN:
            # The same job found by LinkedIn search merges into this opportunity (X8).
            refs.append(
                SourceRef(source=SourceKind.LINKEDIN_SEARCH, source_job_id=job.group(1), url=url)
            )
    extras: dict[str, str] = {
        "post_urn": post.urn,
        "poster_name": post.author_name,
        "poster_headline": post.author_headline,
    }
    if post.author_profile_url:
        extras["poster_profile_url"] = post.author_profile_url
    poster_company = company_from_headline(post.author_headline)
    if poster_company:
        extras["poster_company"] = poster_company
    if assessment.contact_email:
        extras["contact_email"] = assessment.contact_email
    domain = _domain_seen_in_post(post, model.company_domain if model else None)
    if domain:
        extras["company_domain"] = domain
    return JobPosting(
        title=title[:512],
        company=company[:512],
        locations=locations,
        work_mode=model.work_mode if model else WorkMode.UNKNOWN,
        description=post.text,
        apply_route=_route_for(kind, url),
        source_refs=refs,
        posted_at=post.posted_at,
        extras=extras,
    )


class PostRouter:
    """Turns an assessed post into a :class:`PostDecision` and its opportunity effects."""

    def __init__(self, opportunities: OpportunityStore) -> None:
        self._opportunities = opportunities

    async def route(
        self, member_id: str, post: LinkedInPost, assessment: PostAssessment
    ) -> PostDecision:
        """Route one post (D3). Never sends or submits anything itself."""
        reasons = list(assessment.reasons)
        company = _company(post, assessment)

        if assessment.scam_flags:
            return await self._scam(member_id, post, assessment, company, reasons)
        if not assessment.classified:
            return self._decision(post, PostRoute.UNCLASSIFIED, reasons, assessment)
        if not assessment.is_hiring:
            return self._decision(
                post, PostRoute.SKIP_NOT_HIRING, [*reasons, "not a hiring post"], assessment
            )
        if not assessment.role_fit:
            return self._decision(
                post, PostRoute.SKIP_NOT_FIT, [*reasons, "not an SDE role"], assessment
            )
        if company is None:
            return self._decision(
                post, PostRoute.SKIP_INCOMPLETE, [*reasons, "company unknown"], assessment
            )

        cta = assessment.call_to_action
        if cta is CallToAction.NONE and assessment.apply_url:
            cta = CallToAction.JOB_LINK
        if cta is CallToAction.JOB_LINK:
            if not assessment.apply_url:
                return await self._park(
                    member_id,
                    post,
                    assessment,
                    company,
                    PostRoute.REVIEW,
                    ParkReason.LOW_CONFIDENCE,
                    [*reasons, "job link not found in the post"],
                    "Open the post and apply from its link yourself",
                )
            posting = posting_from_post(
                post,
                assessment,
                company=company,
                kind=ApplyRouteKind.EXTERNAL_PORTAL,
                url=assessment.apply_url,
            )
            return await self._create(
                member_id, post, assessment, posting, PostRoute.APPLY, [*reasons, "job link"]
            )
        if cta is CallToAction.EMAIL_ME:
            if not assessment.outreach_ok:
                return await self._park(
                    member_id,
                    post,
                    assessment,
                    company,
                    PostRoute.REVIEW,
                    ParkReason.LOW_CONFIDENCE,
                    reasons,
                    "Check the post and decide whether to email the author",
                )
            url = f"mailto:{assessment.contact_email}" if assessment.contact_email else None
            posting = posting_from_post(
                post, assessment, company=company, kind=ApplyRouteKind.EMAIL, url=url
            )
            return await self._create(
                member_id, post, assessment, posting, PostRoute.OUTREACH, [*reasons, "email me"]
            )
        if cta in {CallToAction.DM_ME, CallToAction.COMMENT}:
            action = (
                "Message the author on LinkedIn yourself"
                if cta is CallToAction.DM_ME
                else "Comment on the post yourself"
            )
            return await self._park(
                member_id,
                post,
                assessment,
                company,
                PostRoute.PARK_DM,
                ParkReason.DM_OR_COMMENT,
                [*reasons, cta.value],
                action,
            )
        return self._decision(
            post, PostRoute.SKIP_NO_ROUTE, [*reasons, "no way to apply in the post"], assessment
        )

    # ------------------------------------------------------------------ effects

    def _decision(
        self,
        post: LinkedInPost,
        route: PostRoute,
        reasons: list[str],
        assessment: PostAssessment,
        *,
        opportunity_id: str | None = None,
        created: bool = False,
    ) -> PostDecision:
        return PostDecision(
            post_id=post.post_id,
            route=route,
            reasons=reasons,
            scam_flags=assessment.scam_flags,
            opportunity_id=opportunity_id,
            created_opportunity=created,
        )

    async def _create(
        self,
        member_id: str,
        post: LinkedInPost,
        assessment: PostAssessment,
        posting: JobPosting,
        route: PostRoute,
        reasons: list[str],
    ) -> PostDecision:
        result = await self._opportunities.upsert_posting(member_id, posting)
        if not result.created:
            reasons = [
                *reasons,
                f"merged into existing opportunity ({result.opportunity.state.value})",
            ]
            kept = result.opportunity.posting.apply_route.kind
            if kept is not posting.apply_route.kind:
                # upsert_posting merges source refs only; the existing route is kept.
                reasons.append(f"existing apply route kept ({kept.value})")
        return self._decision(
            post,
            route,
            reasons,
            assessment,
            opportunity_id=result.opportunity.id,
            created=result.created,
        )

    async def _park(
        self,
        member_id: str,
        post: LinkedInPost,
        assessment: PostAssessment,
        company: str,
        route: PostRoute,
        reason: ParkReason,
        reasons: list[str],
        action: str,
    ) -> PostDecision:
        kind = {
            CallToAction.DM_ME: ApplyRouteKind.LINKEDIN_DM,
            CallToAction.COMMENT: ApplyRouteKind.COMMENT,
        }.get(assessment.call_to_action, ApplyRouteKind.UNKNOWN)
        posting = posting_from_post(post, assessment, company=company, kind=kind, url=post.url)
        result = await self._opportunities.upsert_posting(member_id, posting)
        opp = result.opportunity
        if result.created:
            await self._opportunities.park(
                member_id,
                opp.id,
                ParkInfo(
                    reason=reason, detail="; ".join(reasons)[:500], action=action, step="collector"
                ),
            )
        else:
            # A stranger's post must never change a job found through another source.
            reasons = [*reasons, _MERGED_UNCHANGED]
        return self._decision(
            post, route, reasons, assessment, opportunity_id=opp.id, created=result.created
        )

    async def _scam(
        self,
        member_id: str,
        post: LinkedInPost,
        assessment: PostAssessment,
        company: str | None,
        reasons: list[str],
    ) -> PostDecision:
        """D5: a new scam job is recorded as skipped (reason ``scam``) and never acted on."""
        reasons = [*reasons, "scam flags: never acted on"]
        if company is None:
            return self._decision(post, PostRoute.SKIP_SCAM, reasons, assessment)
        posting = posting_from_post(
            post, assessment, company=company, kind=ApplyRouteKind.UNKNOWN, url=post.url
        )
        result = await self._opportunities.upsert_posting(member_id, posting)
        opp = result.opportunity
        detail = ", ".join(f.value for f in assessment.scam_flags)
        if result.created:
            await self._opportunities.record_screening(
                member_id,
                opp.id,
                ScreeningDecision(
                    eligible=False,
                    outcome=LifecycleState.SCREENED_SKIPPED,
                    reasons=[ScreeningReason(code=ScreenCode.SCAM, detail=detail)],
                ),
            )
        else:
            # The scam post matched a job from another source: the flags stay on the
            # post log, but a stranger's post never skips or parks that job.
            reasons = [*reasons, _MERGED_UNCHANGED]
        return self._decision(
            post,
            PostRoute.SKIP_SCAM,
            reasons,
            assessment,
            opportunity_id=opp.id,
            created=result.created,
        )


def _domain_seen_in_post(post: LinkedInPost, claimed: str | None) -> str | None:
    """Keep the model's company domain only if the post itself shows that domain in a
    company address or a non-portal link (no hallucinated or injected domains, S3)."""
    if not claimed:
        return None
    wanted = registrable_domain(claimed.strip().lower().removeprefix("www."))
    seen = {registrable_domain(e) for e in post.emails if not is_free_mail(e)}
    for link in post.links:
        host = (urlsplit(link).hostname or "").lower()
        if host and portal_for_url(link) is PortalKind.UNKNOWN and not host.endswith("lnkd.in"):
            seen.add(registrable_domain(host))
    return wanted if wanted and wanted in seen else None


def _company(post: LinkedInPost, assessment: PostAssessment) -> str | None:
    if assessment.model is not None and assessment.model.company:
        return assessment.model.company.strip() or None
    return company_from_headline(post.author_headline)
