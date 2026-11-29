"""Drive the portal over plain HTTP as the synthetic applicant "Asha Test".

Used by the snapshot export and the testbed's own tests; end-to-end tests can use it to
put the portal into a known state. It is not the engine: it reads the form token and
the verification code straight from :class:`PortalState`, which the engine never can.
"""

from __future__ import annotations

from collections.abc import Mapping

import httpx

from snoozehire.contracts.tools import OtpKind

from .catalog import CATALOG, Step, steps_for
from .state import ApplicationRecord, PortalState

__all__ = ["ASHA_ANSWERS", "ASHA_PERSONAL", "SAMPLE_DOCX", "SAMPLE_PDF", "Walker"]

ASHA_PERSONAL: dict[str, str] = {
    "first_name": "Asha",
    "last_name": "Test",
    "email": "asha.test@example.com",
    "phone": "+1-555-0100",
    "city": "Pune",
    "linkedin_url": "",
}
"""Step 1 answers of the synthetic persona (555-01xx numbers are reserved for fiction)."""

ASHA_ANSWERS: dict[str, str] = {
    "work_authorization": "Yes",
    "needs_sponsorship": "No",
    "notice_period": "30 days",
    "years_experience": "4",
    "expected_salary": "",
    "why_acme": "",
    "gender": "Prefer not to say",
}
"""Questions-step answers of the synthetic persona."""

SAMPLE_PDF = b"%PDF-1.4\n% Asha Test synthetic resume\n1 0 obj << >> endobj\ntrailer << >>\n%%EOF\n"
"""A tiny file that passes the portal's PDF check (it is not a renderable PDF)."""

SAMPLE_DOCX = b"PK\x03\x04synthetic-docx-for-asha-test"
"""A tiny file that passes the portal's DOCX check."""


class Walker:
    """One applicant session against a testbed app (ASGI or real HTTP client)."""

    def __init__(self, client: httpx.AsyncClient, state: PortalState) -> None:
        """Use ``client`` (``base_url`` set, redirects not followed) and ``state``."""
        self.client = client
        self.state = state
        self.application_id: str | None = None

    @property
    def record(self) -> ApplicationRecord:
        """The current application record."""
        if self.application_id is None:
            msg = "call start() first"
            raise RuntimeError(msg)
        record = self.state.application(self.application_id)
        if record is None:
            msg = f"unknown application {self.application_id!r}"
            raise RuntimeError(msg)
        return record

    def path(self, step: Step | str) -> str:
        """Path of ``step`` (or ``"submit"``, ``"confirmation"``...) of this application."""
        return f"/applications/{self.record.id}/{step}"

    async def follow(self, response: httpx.Response) -> httpx.Response:
        """GET the redirect target of ``response`` (or return it unchanged)."""
        location = response.headers.get("location")
        if response.status_code not in {301, 302, 303, 307} or not location:
            return response
        return await self.client.get(location)

    async def start(self, job_id: str) -> httpx.Response:
        """Open the apply URL; on success remember the application and return step 1."""
        self.application_id = None
        response = await self.client.get(f"/jobs/{job_id}/apply")
        if response.status_code != 303:
            return response
        location = response.headers["location"]
        self.application_id = location.split("/")[2]
        return await self.client.get(location)

    async def get(self, step: Step | str) -> httpx.Response:
        """GET one step page."""
        return await self.client.get(self.path(step))

    async def post(
        self,
        step: Step | str,
        data: Mapping[str, str],
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
        *,
        token: str | None = None,
    ) -> httpx.Response:
        """POST ``data`` (plus the form token) to ``step``."""
        payload = {"form_token": self.record.form_token if token is None else token, **data}
        return await self.client.post(self.path(step), data=payload, files=files)

    async def personal(self, **overrides: str) -> httpx.Response:
        """Submit the "About you" step."""
        return await self.post(Step.PERSONAL, {**ASHA_PERSONAL, **overrides})

    async def resume(
        self,
        content: bytes = SAMPLE_PDF,
        filename: str = "asha_test_resume.pdf",
        content_type: str = "application/pdf",
        cover_letter: tuple[str, bytes, str] | None = None,
    ) -> httpx.Response:
        """Upload a resume (and optionally a cover letter)."""
        files: dict[str, tuple[str, bytes, str]] = {"resume": (filename, content, content_type)}
        if cover_letter is not None:
            files["cover_letter"] = cover_letter
        return await self.post(Step.RESUME, {}, files)

    async def questions(self, **overrides: str) -> httpx.Response:
        """Answer the questions step."""
        return await self.post(Step.QUESTIONS, {**ASHA_ANSWERS, **overrides})

    async def verify(self, code: str | None = None) -> httpx.Response:
        """Open the verify page (sends the email) and post the code (default: the right one)."""
        page = await self.get(Step.VERIFY)
        if page.status_code != 200:
            return page
        if code is None:
            code = self.state.latest_code(self.record.email) or ""
        return await self.post(Step.VERIFY, {"verification_code": code})

    async def open_verification_link(self) -> httpx.Response:
        """Open the verify page (sends the link email) and then the emailed link."""
        await self.get(Step.VERIFY)
        link = self.state.latest_link(self.record.email)
        if link is None:
            msg = "no verification link was sent"
            raise RuntimeError(msg)
        return await self.client.get(link)

    async def submit(self, referral_code: str = "") -> httpx.Response:
        """Press "Submit application" (POST the review form)."""
        return await self.post("submit", {"referral_code": referral_code})

    async def complete(self, job_id: str) -> httpx.Response:
        """Run every step of ``job_id``'s flow and submit; returns the last response (the
        apply page itself when the portal refuses to start, e.g. closed or a bot wall)."""
        first = await self.start(job_id)
        if self.application_id is None:
            return first
        response = await self.personal()
        for step in steps_for(CATALOG[job_id].scenario)[1:]:
            if step is Step.RESUME:
                response = await self.resume()
            elif step is Step.QUESTIONS:
                response = await self.questions()
            elif step is Step.VERIFY:
                if self.record.submitted:
                    break
                if CATALOG[job_id].otp_kind is OtpKind.LINK:
                    response = await self.open_verification_link()
                else:
                    response = await self.verify()
            elif step is Step.REVIEW:
                response = await self.submit()
            else:
                break
            if response.status_code not in {200, 303}:
                break
        return response
