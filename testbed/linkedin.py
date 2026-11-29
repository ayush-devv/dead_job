"""A LinkedIn-like fixture site for discovery and collector tests (A1, A2, D1-D5, S1, S7).

Local and fictional: the markup borrows the *structure* of public job-search and feed
pages (card classes, ``urn:li:...`` data attributes) so parsers have something
realistic to read, but every company, person, post and ID is made up. By default the
portal app mounts it under ``/linkedin``; :func:`create_linkedin_app` also serves it
standalone (for example on its own port).

Pages:

* ``/jobs/search/?keywords=&location=&start=`` - result cards, 10 per page; a "No
  matching jobs found." page for zero results; a redirect to ``/authwall`` while the
  state says "blocked", so "blocked" is never confused with "zero results" (BF16).
* ``/jobs/view/{id}/`` - a job page with Easy Apply, an off-site Apply link to the Acme
  Careers portal (B1), or "No longer accepting applications" (BF1).
* ``/feed/`` - hiring posts for the collector: apply link, "email me", "DM me",
  "comment", a scam, and non-hiring posts (:data:`FEED_POSTS` holds the expected labels).
* ``/search/results/content/?keywords=`` - the post search the collector runs for a
  ``linkedin_post`` saved search (D1): the same posts, newest first.
* ``/checkpoint/challenge/`` - an account warning page (S7 auto-pause).
* ``/authwall`` - a sign-in wall.

Every request is counted in :meth:`PortalState.linkedin_hits` (S1 budget tests).
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from snoozehire.contracts.jobs import ApplyRouteKind

from . import signals
from .rendering import render
from .settings import TestbedSettings
from .state import PortalState

__all__ = [
    "FEED_POSTS",
    "LINKEDIN_JOBS",
    "PAGE_SIZE",
    "FeedPost",
    "LinkedInJob",
    "create_linkedin_app",
    "search_jobs",
]

PAGE_SIZE = 10
"""Result cards per search page (pagination by ``start``)."""


@dataclass(frozen=True, slots=True)
class LinkedInJob:
    """One fictional job on the LinkedIn-like site."""

    job_id: str
    title: str
    company: str
    location: str
    posted_on: str
    posted_label: str
    description: str
    seniority: str = "Mid-Senior level"
    employment_type: str = "Full-time"
    workplace: str = "Hybrid"
    easy_apply: bool = False
    careers_job_id: str | None = None
    """Testbed portal job the off-site "Apply" link opens (B1)."""
    closed: bool = False
    applicants: str = "Over 100 applicants"

    @property
    def urn(self) -> str:
        """``urn:li:jobPosting:<id>``."""
        return f"urn:li:jobPosting:{self.job_id}"

    @property
    def apply_kind(self) -> ApplyRouteKind:
        """How this job is applied to (A5, B1)."""
        if self.easy_apply:
            return ApplyRouteKind.LINKEDIN_EASY_APPLY
        if self.careers_job_id is not None:
            return ApplyRouteKind.EXTERNAL_PORTAL
        return ApplyRouteKind.UNKNOWN


LINKEDIN_JOBS: tuple[LinkedInJob, ...] = (
    LinkedInJob(
        "4100000001",
        "Backend Engineer II",
        "Acme Careers Testbed",
        "Pune, Maharashtra, India",
        "2026-11-27",
        "2 days ago",
        "We need Python, FastAPI and PostgreSQL. 2+ years.",
        careers_job_id="backend-1",
    ),
    LinkedInJob(
        "4100000002",
        "Senior Python Developer",
        "Example Corp",
        "Hyderabad, Telangana, India",
        "2026-11-28",
        "1 day ago",
        "Python, Django and AWS. 4-7 years of experience. Hybrid, 3 days a week in office.",
        easy_apply=True,
    ),
    LinkedInJob(
        "4100000003",
        "Software Engineer - Platform",
        "Sample Systems",
        "Bangalore Urban, Karnataka, India",
        "2026-11-26",
        "3 days ago",
        "Build developer tooling in Python and Go. Kubernetes experience is a plus. 2+ years.",
        easy_apply=True,
    ),
    LinkedInJob(
        "4100000004",
        "Data Engineer",
        "Acme Careers Testbed",
        "Pune, Maharashtra, India",
        "2026-11-25",
        "4 days ago",
        "Build batch and streaming pipelines in Python and SQL. 2+ years.",
        workplace="On-site",
        careers_job_id="data-3",
    ),
    LinkedInJob(
        "4100000005",
        "Backend Developer (Go)",
        "Placeholder Labs",
        "Gurgaon, Haryana, India",
        "2026-11-24",
        "5 days ago",
        "Go, gRPC and PostgreSQL. 3+ years building backend services.",
    ),
    LinkedInJob(
        "4100000006",
        "SDE 2 - Payments",
        "Fictional Fintech",
        "Bengaluru, Karnataka, India",
        "2026-11-28",
        "1 day ago",
        "Java or Python, payments domain, 3-5 years. Salary: INR 30-40 LPA.",
        easy_apply=True,
    ),
    LinkedInJob(
        "4100000007",
        "Staff Software Engineer",
        "Example Corp",
        "Hyderabad, Telangana, India",
        "2026-11-20",
        "1 week ago",
        "Lead architecture across teams. 10+ years of experience with distributed systems.",
        seniority="Director",
    ),
    LinkedInJob(
        "4100000008",
        "Python Engineer Intern",
        "Demo Data Co",
        "Pune, Maharashtra, India",
        "2026-11-27",
        "2 days ago",
        "Six-month internship for students. Python and SQL basics.",
        seniority="Internship",
        employment_type="Internship",
        easy_apply=True,
    ),
    LinkedInJob(
        "4100000009",
        "Frontend Engineer",
        "Acme Careers Testbed",
        "India (Remote)",
        "2026-11-26",
        "3 days ago",
        "Build the candidate-facing web app with TypeScript and React.",
        workplace="Remote",
        careers_job_id="frontend-4",
    ),
    LinkedInJob(
        "4100000010",
        "Backend Engineer",
        "Example Corp",
        "London, England, United Kingdom",
        "2026-11-27",
        "2 days ago",
        "Python and PostgreSQL. Right to work in the UK required. No visa sponsorship.",
        easy_apply=True,
    ),
    LinkedInJob(
        "4100000011",
        "Full Stack Engineer",
        "Sample Systems",
        "United States (Remote)",
        "2026-11-23",
        "6 days ago",
        "Python and React. US work authorization required.",
        workplace="Remote",
        easy_apply=True,
    ),
    LinkedInJob(
        "4100000012",
        "QA Automation Engineer",
        "Placeholder Labs",
        "Pune, Maharashtra, India",
        "2026-10-01",
        "2 months ago",
        "Playwright and Python test automation. 2+ years.",
        closed=True,
    ),
)
"""Every LinkedIn-like job, in search order."""

_JOBS_BY_ID = {job.job_id: job for job in LINKEDIN_JOBS}


@dataclass(frozen=True, slots=True)
class FeedPost:
    """One fictional feed post with the label a collector should reach (D1-D5, QA2)."""

    activity_id: str
    author: str
    author_slug: str
    headline: str
    posted_label: str
    posted_on: str
    text: str
    """Post text; ``{careers}`` is replaced by the careers site URL."""
    is_hiring: bool
    route: ApplyRouteKind | None
    """Expected routing: external portal, email, DM, comment, or None for non-hiring."""
    scam: bool = False
    contact_email: str | None = None
    email_matches_company: bool | None = None
    """For "email me" posts: does the email domain match the company (O2)?"""

    @property
    def urn(self) -> str:
        """``urn:li:activity:<id>``."""
        return f"urn:li:activity:{self.activity_id}"


FEED_POSTS: tuple[FeedPost, ...] = (
    FeedPost(
        "7400000000000000001",
        "Meera Sample",
        "meera-sample",
        "Engineering Manager at Acme Careers Testbed",
        "1d",
        "2026-11-28",
        "We're hiring a Backend Engineer II in Pune (hybrid). Python, FastAPI and PostgreSQL, "
        "2+ years. Apply here: {careers}/jobs/backend-1 #hiring",
        is_hiring=True,
        route=ApplyRouteKind.EXTERNAL_PORTAL,
    ),
    FeedPost(
        "7400000000000000002",
        "Rahul Placeholder",
        "rahul-placeholder",
        "Talent Partner at Example Corp",
        "2d",
        "2026-11-27",
        "Example Corp is hiring Senior Python Developers in Hyderabad, 4-7 years. Send your "
        "resume to careers@example.com with the subject 'Python Developer'.",
        is_hiring=True,
        route=ApplyRouteKind.EMAIL,
        contact_email="careers@example.com",
        email_matches_company=True,
    ),
    FeedPost(
        "7400000000000000003",
        "Kiran Fictional",
        "kiran-fictional",
        "HR at Placeholder Labs",
        "3d",
        "2026-11-26",
        "Placeholder Labs is hiring Go backend developers in Gurgaon. Mail your CV to "
        "placeholder.labs.hr@freemail.example today.",
        is_hiring=True,
        route=ApplyRouteKind.EMAIL,
        contact_email="placeholder.labs.hr@freemail.example",
        email_matches_company=False,
    ),
    FeedPost(
        "7400000000000000004",
        "Anil Example",
        "anil-example",
        "Engineering Lead at Fictional Fintech",
        "5h",
        "2026-11-29",
        "Looking for SDE 2s in Bengaluru for our payments team. DM me your profile!",
        is_hiring=True,
        route=ApplyRouteKind.LINKEDIN_DM,
    ),
    FeedPost(
        "7400000000000000005",
        "Divya Demo",
        "divya-demo",
        "Recruiter at Demo Data Co",
        "6h",
        "2026-11-29",
        "Hiring data engineers in Pune! Comment 'interested' below and I will reach out.",
        is_hiring=True,
        route=ApplyRouteKind.COMMENT,
    ),
    FeedPost(
        "7400000000000000006",
        "Quick Jobs Placement",
        "quick-jobs-placement",
        "Placement agency",
        "1d",
        "2026-11-28",
        "URGENT hiring, work from home! Earn INR 50,000 a week, no interview. Pay a refundable "
        "registration fee of INR 1,999 to confirm your slot. WhatsApp +1-555-0199 now.",
        is_hiring=True,
        route=ApplyRouteKind.UNKNOWN,
        scam=True,
    ),
    FeedPost(
        "7400000000000000007",
        "Sana Sample",
        "sana-sample",
        "Software Engineer at Sample Systems",
        "2d",
        "2026-11-27",
        "Excited to share that I've started a new position as Software Engineer at Sample Systems!",
        is_hiring=False,
        route=None,
    ),
    FeedPost(
        "7400000000000000008",
        "Vikram Placeholder",
        "vikram-placeholder",
        "Backend developer, open to work",
        "4d",
        "2026-11-25",
        "I'm #opentowork for backend roles in Pune or remote. Python, FastAPI, 3 years. "
        "Referrals welcome!",
        is_hiring=False,
        route=None,
    ),
)
"""Feed posts with their expected collector labels (never rendered into the page)."""


def search_jobs(keywords: str = "", location: str = "") -> list[LinkedInJob]:
    """Jobs whose title, company or description contain every keyword and whose location
    contains ``location`` (case-insensitive); empty filters match everything."""
    words = keywords.lower().split()
    place = location.strip().lower()
    found: list[LinkedInJob] = []
    for job in LINKEDIN_JOBS:
        haystack = f"{job.title} {job.company} {job.description}".lower()
        if all(word in haystack for word in words) and place in job.location.lower():
            found.append(job)
    return found


def create_linkedin_app(settings: TestbedSettings, state: PortalState) -> FastAPI:
    """The LinkedIn-like fixture site as its own ASGI app."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def prefix(request: Request) -> str:
        return str(request.scope.get("root_path", "")).rstrip("/")

    def careers(request: Request) -> str:
        if settings.careers_base_url:
            return settings.careers_base_url.rstrip("/")
        return f"{request.url.scheme}://{request.url.netloc}"

    async def search(
        request: Request, keywords: str = "", location: str = "", start: int = 0
    ) -> Response:
        state.count_linkedin(request.url.path)
        if state.linkedin_blocked:
            return RedirectResponse(
                f"{prefix(request)}{signals.LINKEDIN_AUTHWALL_PATH}?trk=guest_jobs_search",
                status_code=303,
            )
        found = search_jobs(keywords, location)
        start = max(0, start)
        page = found[start : start + PAGE_SIZE]
        next_start = start + PAGE_SIZE if start + PAGE_SIZE < len(found) else None
        return render(
            "linkedin/search.html",
            prefix=prefix(request),
            keywords=keywords,
            location=location,
            total=len(found),
            jobs=page,
            next_start=next_start,
        )

    async def job_view(request: Request, job_id: str) -> HTMLResponse:
        state.count_linkedin(request.url.path)
        job = _JOBS_BY_ID.get(job_id)
        if job is None:
            return render("linkedin/not_found.html", 404, prefix=prefix(request))
        return render(
            "linkedin/job_view.html",
            prefix=prefix(request),
            job=job,
            careers=careers(request),
            closed_text=signals.LINKEDIN_CLOSED_TEXT,
        )

    async def feed(request: Request) -> HTMLResponse:
        state.count_linkedin(request.url.path)
        base = careers(request)
        posts = [(post, post.text.replace("{careers}", base)) for post in FEED_POSTS]
        return render("linkedin/feed.html", prefix=prefix(request), posts=posts)

    async def checkpoint(request: Request) -> HTMLResponse:
        state.count_linkedin(request.url.path)
        return render(
            "linkedin/checkpoint.html",
            prefix=prefix(request),
            warning_text=signals.LINKEDIN_WARNING_TEXT,
        )

    async def authwall(request: Request) -> HTMLResponse:
        state.count_linkedin(request.url.path)
        return render("linkedin/authwall.html", prefix=prefix(request))

    html = HTMLResponse
    app.add_api_route("/jobs/search/", search, methods=["GET"])
    app.add_api_route("/jobs/view/{job_id}/", job_view, methods=["GET"], response_class=html)
    app.add_api_route("/feed/", feed, methods=["GET"], response_class=html)
    app.add_api_route("/search/results/content/", feed, methods=["GET"], response_class=html)
    app.add_api_route(
        signals.LINKEDIN_WARNING_PATH, checkpoint, methods=["GET"], response_class=html
    )
    app.add_api_route(
        signals.LINKEDIN_AUTHWALL_PATH, authwall, methods=["GET"], response_class=html
    )
    return app
