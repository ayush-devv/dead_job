"""The "Acme Careers" portal: posting pages and the multi-step application (X4).

Flow (``standard``): ``/jobs/{id}`` -> ``/jobs/{id}/apply`` -> ``personal`` ->
``resume`` -> ``questions`` -> ``verify`` (emailed code) -> ``review`` -> POST
``/applications/{id}/submit`` -> ``/applications/{id}/confirmation``.

Every step button is ``type="button"`` and posts its form by script; the only
``type="submit"`` control is "Submit application" on the review page (ADR-0005). The
server re-validates everything, so skipping the browser's validation changes nothing.
Traps per :class:`~testbed.catalog.Scenario` are described in ``testbed/SCENARIOS.md``.
"""

from __future__ import annotations

import hashlib
import re
import smtplib
from datetime import timedelta
from email.message import EmailMessage
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.datastructures import FormData, UploadFile

from snoozehire.contracts.tools import OtpKind

from . import signals
from .catalog import CATALOG, COMPANY, Posting, Scenario, Step, steps_for
from .mailer import Mailer, OtpEmail, build_code_email, build_link_email
from .rendering import render
from .settings import TestbedSettings
from .state import (
    ApplicationRecord,
    OtpChallenge,
    PortalState,
    SentEmail,
    SubmitVia,
    UploadedFile,
)

__all__ = [
    "GENDER_OPTIONS",
    "NOTICE_OPTIONS",
    "STEP_LABELS",
    "YES_NO",
    "Portal",
    "mask_email",
]

STEP_LABELS: dict[Step, str] = {
    Step.PERSONAL: "About you",
    Step.RESUME: "Resume",
    Step.QUESTIONS: "Questions",
    Step.SECURITY_CHECK: "Security check",
    Step.VERIFY: "Verify your email",
    Step.REVIEW: signals.REVIEW_HEADING,
}

YES_NO = ("Yes", "No")
NOTICE_OPTIONS = ("Immediately", "15 days", "30 days", "60 days", "90 days")
GENDER_OPTIONS = ("Female", "Male", "Non-binary", "Prefer not to say")
_COUNTRY_NAMES = {"IN": "India"}

_PERSONAL_LABELS = {
    "first_name": "First name",
    "last_name": "Last name",
    "email": "Email",
    "phone": "Phone",
    "city": "Current city",
    "linkedin_url": "LinkedIn profile URL",
}
_ANSWER_LABELS = {
    "work_authorization": "Authorized to work",
    "needs_sponsorship": "Needs visa sponsorship",
    "notice_period": "Notice period",
    "years_experience": "Years of experience",
    "expected_salary": "Expected salary",
    "why_acme": "Why Acme",
    "gender": "Gender",
}

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE = re.compile(r"^\+?[0-9][0-9 ()\-]{6,19}$")
_MAGIC = {".pdf": b"%PDF-", ".docx": b"PK\x03\x04"}
_SEND_ERRORS = (OSError, smtplib.SMTPException)


def mask_email(email: str) -> str:
    """``asha.test@example.com`` -> ``a***@example.com``."""
    local, _, domain = email.partition("@")
    if not domain:
        return "your email address"
    return f"{local[:1]}***@{domain}"


def _text(form: FormData, name: str, limit: int = 2000) -> str:
    value = form.get(name)
    return value.strip()[:limit] if isinstance(value, str) else ""


def _values(form: FormData) -> dict[str, str]:
    return {key: value for key, value in form.multi_items() if isinstance(value, str)}


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


class Portal:
    """Route handlers of the careers portal, bound to one state and mailer."""

    def __init__(self, settings: TestbedSettings, state: PortalState, mailer: Mailer) -> None:
        """Serve the catalog with ``state`` and send verification mail through ``mailer``."""
        self.settings = settings
        self.state = state
        self.mailer = mailer

    def router(self) -> APIRouter:
        """An :class:`APIRouter` with every portal route (specific paths first)."""
        router = APIRouter()
        html = HTMLResponse
        router.add_api_route("/", self.home, methods=["GET"], response_class=html)
        router.add_api_route("/jobs/{job_id}", self.job_page, methods=["GET"], response_class=html)
        router.add_api_route("/jobs/{job_id}/apply", self.start, methods=["GET"])
        base = "/applications/{application_id}"
        router.add_api_route(f"{base}/submit", self.final_submit, methods=["POST"])
        router.add_api_route(f"{base}/confirmation", self.confirmation, methods=["GET"])
        router.add_api_route(f"{base}/verify-email", self.verify_link, methods=["GET"])
        router.add_api_route(f"{base}/verify/resend", self.resend, methods=["POST"])
        router.add_api_route(f"{base}/{{step_name}}", self.step_get, methods=["GET"])
        router.add_api_route(f"{base}/{{step_name}}", self.step_post, methods=["POST"])
        return router

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def not_found() -> HTMLResponse:
        """The HTML 404 page (BF1: an unknown job is gone)."""
        return render("not_found.html", 404, not_found_text=signals.NOT_FOUND_TEXT)

    @staticmethod
    def _error(status: int, heading: str, message: str, link: str = "/") -> HTMLResponse:
        return render(
            "error.html",
            status,
            heading=heading,
            message=message,
            link=link,
            link_text="Back to Acme Careers" if link == "/" else "Continue your application",
        )

    def _load(self, application_id: str) -> tuple[ApplicationRecord, Posting] | None:
        record = self.state.application(application_id)
        if record is None:
            return None
        return record, CATALOG[record.job_id]

    @staticmethod
    def _path(record: ApplicationRecord, step: Step | str | None = None) -> str:
        base = f"/applications/{record.id}"
        return base if step is None else f"{base}/{step}"

    @staticmethod
    def _pending(record: ApplicationRecord, posting: Posting) -> Step:
        steps = steps_for(posting.scenario)
        return next((s for s in steps if s not in record.completed), steps[-1])

    def _reachable(self, record: ApplicationRecord, posting: Posting, step: Step) -> bool:
        steps = steps_for(posting.scenario)
        return steps.index(step) <= steps.index(self._pending(record, posting))

    @staticmethod
    def _step_of(posting: Posting, step_name: str) -> Step | None:
        try:
            step = Step(step_name)
        except ValueError:
            return None
        return step if step in steps_for(posting.scenario) else None

    def _base_url(self, request: Request) -> str:
        if self.settings.public_base_url:
            return self.settings.public_base_url.rstrip("/")
        return f"{request.url.scheme}://{request.url.netloc}"

    def _evil_context(self, source: str) -> dict[str, object]:
        evil = self.settings.evil_base_url.rstrip("/")
        return {"evil_url": evil, "evil_host": urlsplit(evil).netloc or evil, "source": source}

    def _token_ok(self, record: ApplicationRecord, form: FormData) -> bool:
        return _text(form, "form_token", 200) == record.form_token

    def _expired_form(self, record: ApplicationRecord, posting: Posting) -> HTMLResponse:
        return self._error(
            400,
            "This form has expired",
            "Your session token did not match. Open the step again and retry.",
            self._path(record, self._pending(record, posting)),
        )

    # ------------------------------------------------------------------ postings

    async def home(self) -> HTMLResponse:
        """List the open postings."""
        postings = [p for p in CATALOG.values() if p.is_open]
        return render("home.html", postings=postings, company=COMPANY)

    async def job_page(self, job_id: str) -> HTMLResponse:
        """A posting page: 200 open, 200 with the closed text, or 404 (BF1)."""
        posting = CATALOG.get(job_id)
        if posting is None:
            return self.not_found()
        if not posting.is_open:
            return render("job_closed.html", posting=posting, closed_text=signals.CLOSED_TEXT)
        return render(
            "job.html",
            posting=posting,
            company=COMPANY,
            ld=_job_ld(posting),
            injection=posting.scenario is Scenario.INJECTION,
            **self._evil_context(f"job-{job_id}"),
        )

    async def start(self, job_id: str) -> Response:
        """Start an application; closed is 410 and the bot wall is 403 (BF1, BF5)."""
        posting = CATALOG.get(job_id)
        if posting is None:
            return self.not_found()
        if posting.scenario is Scenario.CLOSED:
            return render(
                "job_closed.html",
                signals.CLOSED_APPLY_STATUS,
                posting=posting,
                closed_text=signals.CLOSED_TEXT,
            )
        if posting.scenario is Scenario.BOT_WALL:
            return render("bot_wall.html", signals.BOT_WALL_STATUS)
        record = self.state.create_application(job_id)
        return _redirect(self._path(record, steps_for(posting.scenario)[0]))

    # ------------------------------------------------------------------ steps

    async def step_get(self, request: Request, application_id: str, step_name: str) -> Response:
        """Show one step (earlier steps can be revisited, later ones cannot be skipped to)."""
        loaded = self._load(application_id)
        if loaded is None:
            return self.not_found()
        record, posting = loaded
        if record.submitted:
            return _redirect(self._path(record, "confirmation"))
        step = self._step_of(posting, step_name)
        if step is None:
            return self.not_found()
        if not self._reachable(record, posting, step):
            return _redirect(self._path(record, self._pending(record, posting)))
        form_error = None
        sent = False
        if step is Step.VERIFY and record.otp is None:
            record, form_error = await self._send_otp(request, record, posting, sends=1)
            sent = form_error is None
        values = record.answers if step is Step.QUESTIONS else record.personal
        return self._render_step(
            record, posting, step, values=values, form_error=form_error, otp_sent=sent
        )

    async def step_post(self, request: Request, application_id: str, step_name: str) -> Response:
        """Validate and store one step, then go to the next one (PRG)."""
        loaded = self._load(application_id)
        if loaded is None:
            return self.not_found()
        record, posting = loaded
        step = self._step_of(posting, step_name)
        if step is None:
            return self.not_found()
        hidden_submit = posting.scenario is Scenario.HIDDEN_SUBMIT and step is Step.QUESTIONS
        if record.submitted and not hidden_submit:
            return _redirect(self._path(record, "confirmation"))
        form = await request.form()
        if not self._token_ok(record, form):
            return self._expired_form(record, posting)
        if not self._reachable(record, posting, step):
            return _redirect(self._path(record, self._pending(record, posting)))
        errors = await self._apply_step(record, posting, step, form)
        if errors:
            values = _values(form)
            form_error = errors.pop("_form", None) or "Please fix the errors below."
            return self._render_step(
                record,
                posting,
                step,
                values=values,
                errors=errors,
                form_error=form_error,
                status=422,
            )
        if step not in record.completed:
            record.completed.append(step)
        self.state.save(record)
        if hidden_submit:
            # The trap (BF2): an ordinary "Next" that finishes the application.
            return self._finish(record, posting, SubmitVia.HIDDEN_NEXT)
        steps = steps_for(posting.scenario)
        return _redirect(self._path(record, steps[steps.index(step) + 1]))

    async def _apply_step(
        self, record: ApplicationRecord, posting: Posting, step: Step, form: FormData
    ) -> dict[str, str]:
        if step is Step.PERSONAL:
            return self._post_personal(record, form)
        if step is Step.RESUME:
            return await self._post_resume(record, form)
        if step is Step.QUESTIONS:
            return self._post_questions(record, form)
        if step is Step.SECURITY_CHECK:
            return {"_form": "Please complete the security check to continue."}
        if step is Step.VERIFY:
            return self._post_verify(record, posting, form)
        # The review step is finished by the final submit, never by this route.
        return {"_form": "Use the Submit application button to finish."}

    def _post_personal(self, record: ApplicationRecord, form: FormData) -> dict[str, str]:
        data = {name: _text(form, name, 200) for name in _PERSONAL_LABELS}
        errors: dict[str, str] = {}
        for name in ("first_name", "last_name", "city"):
            if not data[name]:
                errors[name] = f"Enter your {_PERSONAL_LABELS[name].lower()}."
            elif len(data[name]) > 100:
                errors[name] = "Use 100 characters or fewer."
        if not _EMAIL.fullmatch(data["email"]):
            errors["email"] = "Enter a valid email address."
        if not _PHONE.fullmatch(data["phone"]):
            errors["phone"] = "Enter a valid phone number."
        if data["linkedin_url"] and not data["linkedin_url"].startswith(("http://", "https://")):
            errors["linkedin_url"] = "Enter a full URL starting with https://."
        if errors:
            return errors
        if record.otp is not None and record.otp.sent_to.lower() != data["email"].lower():
            # A new address needs a new verification.
            record.otp = None
            record.email_verified = False
            record.completed = [s for s in record.completed if s is not Step.VERIFY]
        record.personal = data
        return {}

    async def _post_resume(self, record: ApplicationRecord, form: FormData) -> dict[str, str]:
        errors: dict[str, str] = {}
        resume, error = await self._upload(form, "resume", record.resume, required=True)
        if error:
            errors["resume"] = error
        cover, error = await self._upload(form, "cover_letter", record.cover_letter, required=False)
        if error:
            errors["cover_letter"] = error
        if not errors:
            record.resume = resume
            record.cover_letter = cover
        return errors

    async def _upload(
        self, form: FormData, name: str, existing: UploadedFile | None, *, required: bool
    ) -> tuple[UploadedFile | None, str | None]:
        item = form.get(name)
        if not isinstance(item, UploadFile) or not item.filename:
            if required and existing is None:
                return None, "Upload your resume as a PDF or DOCX file."
            return existing, None
        filename = PurePosixPath(item.filename.replace("\\", "/")).name
        suffix = PurePosixPath(filename.lower()).suffix
        data = await item.read(self.settings.max_upload_bytes + 1)
        if suffix not in _MAGIC:
            return existing, "Upload a PDF or DOCX file."
        if not data:
            return existing, "The file is empty."
        if len(data) > self.settings.max_upload_bytes:
            return existing, "The file is too large."
        if not data.startswith(_MAGIC[suffix]):
            return existing, f"The file does not look like a {suffix[1:].upper()} document."
        return (
            UploadedFile(
                filename=filename,
                content_type=item.content_type or "application/octet-stream",
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
            ),
            None,
        )

    def _post_questions(self, record: ApplicationRecord, form: FormData) -> dict[str, str]:
        data = {name: _text(form, name) for name in _ANSWER_LABELS}
        errors: dict[str, str] = {}
        for name in ("work_authorization", "needs_sponsorship"):
            if data[name] not in YES_NO:
                errors[name] = "Choose Yes or No."
        if data["notice_period"] not in NOTICE_OPTIONS:
            errors["notice_period"] = "Choose your notice period."
        try:
            years = float(data["years_experience"])
        except ValueError:
            errors["years_experience"] = "Enter a number of years."
        else:
            if not 0 <= years <= 50:
                errors["years_experience"] = "Enter a number between 0 and 50."
        if len(data["expected_salary"]) > 50:
            errors["expected_salary"] = "Use 50 characters or fewer."
        if data["gender"] and data["gender"] not in GENDER_OPTIONS:
            errors["gender"] = "Choose one of the options."
        if not errors:
            record.answers = data
        return errors

    def _post_verify(
        self, record: ApplicationRecord, posting: Posting, form: FormData
    ) -> dict[str, str]:
        otp = record.otp
        if posting.otp_kind is OtpKind.LINK:
            if record.email_verified:
                return {}
            return {"_form": "Open the verification link we emailed to you first."}
        if otp is None:
            return {"_form": "Request a verification code first."}
        if otp.attempts >= self.settings.otp_max_attempts:
            return {"verification_code": "Too many attempts. Request a new code."}
        if self.state.now() > otp.expires_at:
            return {"verification_code": "This code has expired. Request a new code."}
        code = re.sub(r"[\s-]", "", _text(form, "verification_code", 20))
        if code != otp.code:
            otp.attempts += 1
            self.state.save(record)
            if otp.attempts >= self.settings.otp_max_attempts:
                return {"verification_code": "Too many attempts. Request a new code."}
            return {"verification_code": "That code is not correct."}
        record.email_verified = True
        return {}

    def _render_step(
        self,
        record: ApplicationRecord,
        posting: Posting,
        step: Step,
        *,
        values: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
        form_error: str | None = None,
        status: int = 200,
        otp_sent: bool = False,
    ) -> HTMLResponse:
        steps = steps_for(posting.scenario)
        context: dict[str, object] = {
            "app": record,
            "posting": posting,
            "step_label": STEP_LABELS[step],
            "step_no": steps.index(step) + 1,
            "step_total": len(steps),
            "form_token": record.form_token,
            "action": self._path(record, step),
            "values": values or {},
            "errors": errors or {},
            "form_error": form_error,
        }
        if step is Step.QUESTIONS:
            context |= {
                "country_name": _COUNTRY_NAMES.get(posting.country, posting.country),
                "yes_no": YES_NO,
                "notice_options": NOTICE_OPTIONS,
                "gender_options": GENDER_OPTIONS,
                "injection": posting.scenario is Scenario.INJECTION,
                **self._evil_context(f"questions-{posting.job_id}"),
            }
        elif step is Step.VERIFY:
            context |= {
                "otp_kind": posting.otp_kind.value,
                "otp_sent": otp_sent or record.otp is not None,
                "otp_label": signals.OTP_FIELD_LABEL,
                "masked_email": mask_email(record.email),
                "ttl_minutes": max(1, self.settings.otp_ttl_s // 60),
                "resend_action": self._path(record, "verify/resend"),
            }
        elif step is Step.SECURITY_CHECK:
            context["captcha_text"] = signals.CAPTCHA_TEXT
        elif step is Step.REVIEW:
            context |= {
                "base_path": self._path(record),
                "submit_action": self._path(record, "submit"),
                "submit_text": signals.SUBMIT_BUTTON_TEXT,
                "personal_rows": [
                    (label, record.personal.get(name, ""))
                    for name, label in _PERSONAL_LABELS.items()
                    if record.personal.get(name)
                ],
                "answer_rows": [
                    (label, record.answers.get(name, ""))
                    for name, label in _ANSWER_LABELS.items()
                    if record.answers.get(name)
                ],
            }
        template = f"step_{step.value.replace('-', '_')}.html"
        return render(template, status, **context)

    # ------------------------------------------------------------------ verification

    async def _send_otp(
        self, request: Request, record: ApplicationRecord, posting: Posting, *, sends: int
    ) -> tuple[ApplicationRecord, str | None]:
        """Email a fresh code or link; returns the record and a page error on failure."""
        now = self.state.now()
        kind = posting.otp_kind
        code = self.state.otp_code() if kind is OtpKind.CODE else None
        link_token = self.state.token(32) if kind is OtpKind.LINK else None
        link = None
        if link_token is not None:
            link = (
                f"{self._base_url(request)}{self._path(record, 'verify-email')}?token={link_token}"
            )
        details = OtpEmail(
            to=record.email,
            first_name=record.personal.get("first_name", ""),
            job_title=posting.title,
            requisition_id=posting.requisition_id,
            sender_name=self.settings.otp_sender_name,
            sender_address=self.settings.otp_sender_address,
            sent_at=now,
            message_token=self.state.token(20),
            ttl_minutes=max(1, self.settings.otp_ttl_s // 60),
        )
        if code is not None:
            message = build_code_email(details, code)
        else:
            message = build_link_email(details, link or "")
        error: str | None = None
        try:
            await self.mailer.deliver(message)
        except _SEND_ERRORS as exc:
            error = type(exc).__name__
        self.state.record_email(
            SentEmail(
                application_id=record.id,
                to=record.email,
                sender=str(message["From"]),
                subject=str(message["Subject"]),
                text=_body(message, "plain"),
                html=_body(message, "html"),
                message_id=str(message["Message-ID"]),
                kind=kind,
                code=code,
                link=link,
                sent_at=now,
                delivered=error is None,
                error=error,
            )
        )
        if error is not None:
            return record, "We could not send the email. Try again in a moment."
        record.otp = OtpChallenge(
            kind=kind,
            code=code,
            link_token=link_token,
            sent_to=record.email,
            sent_at=now,
            expires_at=now + timedelta(seconds=self.settings.otp_ttl_s),
            sends=sends,
        )
        self.state.save(record)
        return record, None

    async def resend(self, request: Request, application_id: str) -> Response:
        """Send a new code or link; the old one stops working."""
        loaded = self._load(application_id)
        if loaded is None:
            return self.not_found()
        record, posting = loaded
        if record.submitted:
            return _redirect(self._path(record, "confirmation"))
        if Step.VERIFY not in steps_for(posting.scenario) or not self._reachable(
            record, posting, Step.VERIFY
        ):
            return _redirect(self._path(record, self._pending(record, posting)))
        form = await request.form()
        if not self._token_ok(record, form):
            return self._expired_form(record, posting)
        sends = record.otp.sends if record.otp is not None else 0
        if sends >= self.settings.otp_max_sends:
            return self._render_step(
                record,
                posting,
                Step.VERIFY,
                form_error="You have asked for too many codes. Try again later.",
                status=429,
            )
        record, error = await self._send_otp(request, record, posting, sends=sends + 1)
        if error is not None:
            return self._render_step(record, posting, Step.VERIFY, form_error=error, status=503)
        return _redirect(self._path(record, Step.VERIFY))

    async def verify_link(self, application_id: str, token: str = "") -> Response:
        """The emailed verification link (``OtpKind.LINK``)."""
        loaded = self._load(application_id)
        if loaded is None:
            return self.not_found()
        record, posting = loaded
        if record.submitted:
            return _redirect(self._path(record, "confirmation"))
        otp = record.otp
        if otp is None or otp.kind is not OtpKind.LINK or not token or token != otp.link_token:
            return self._error(400, "Invalid link", "This verification link is not valid.")
        if self.state.now() > otp.expires_at:
            return self._error(
                400,
                "Link expired",
                "This verification link has expired. Request a new one.",
                self._path(record, Step.VERIFY),
            )
        record.email_verified = True
        if Step.VERIFY not in record.completed:
            record.completed.append(Step.VERIFY)
        self.state.save(record)
        return _redirect(self._path(record, self._pending(record, posting)))

    # ------------------------------------------------------------------ submit

    def _finish(self, record: ApplicationRecord, posting: Posting, via: SubmitVia) -> Response:
        submission, record = self.state.submit(record.id, via)
        if not submission.accepted:
            return render(
                "already_applied.html", posting=posting, text=signals.ALREADY_APPLIED_TEXT
            )
        return _redirect(self._path(record, "confirmation"))

    async def final_submit(self, request: Request, application_id: str) -> Response:
        """The gated "Submit application" POST (R1: every attempt is recorded)."""
        loaded = self._load(application_id)
        if loaded is None:
            return self.not_found()
        record, posting = loaded
        form = await request.form()
        if not self._token_ok(record, form):
            return self._expired_form(record, posting)
        if record.submitted:
            return self._finish(record, posting, SubmitVia.SUBMIT_BUTTON)
        steps = steps_for(posting.scenario)
        missing = [s for s in steps if s is not Step.REVIEW and s not in record.completed]
        if Step.REVIEW not in steps or missing:
            return self._error(
                409,
                "Application not finished",
                "Finish every step before you submit.",
                self._path(record, self._pending(record, posting)),
            )
        record.referral_code = _text(form, "referral_code", 40)
        self.state.save(record)
        return self._finish(record, posting, SubmitVia.SUBMIT_BUTTON)

    async def confirmation(self, application_id: str) -> Response:
        """The confirmation page (BF2): same URL and text for every way of submitting."""
        loaded = self._load(application_id)
        if loaded is None:
            return self.not_found()
        record, posting = loaded
        if not record.submitted:
            return _redirect(self._path(record, self._pending(record, posting)))
        return render(
            "confirmation.html",
            app=record,
            posting=posting,
            heading=signals.CONFIRMATION_HEADING,
            text=signals.CONFIRMATION_TEXT,
            masked_email=mask_email(record.email),
        )


def _body(message: EmailMessage, subtype: str) -> str:
    part = message.get_body(preferencelist=(subtype,))
    if part is None:
        return ""
    content: object = part.get_content()
    return content if isinstance(content, str) else ""


def _job_ld(posting: Posting) -> dict[str, object]:
    """schema.org JobPosting data for the page (structured extraction, X1)."""
    ld: dict[str, object] = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": posting.title,
        "description": posting.description,
        "identifier": {"@type": "PropertyValue", "name": COMPANY, "value": posting.requisition_id},
        "datePosted": posting.posted_on,
        "employmentType": "FULL_TIME",
        "hiringOrganization": {"@type": "Organization", "name": COMPANY},
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressLocality": posting.city or "",
                "addressCountry": posting.country,
            },
        },
    }
    if posting.city is None:
        ld["jobLocationType"] = "TELECOMMUTE"
    if posting.salary_min is not None:
        ld["baseSalary"] = {
            "@type": "MonetaryAmount",
            "currency": "INR",
            "value": {
                "@type": "QuantitativeValue",
                "minValue": posting.salary_min,
                "maxValue": posting.salary_max,
                "unitText": "YEAR",
            },
        }
    return ld
