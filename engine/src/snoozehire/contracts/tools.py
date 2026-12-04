"""Engine MCP tools: names, input/output models, job tokens and the handler registry
(ADR-0003, ADR-0005, ADR-0006, ADR-0007, S3, SEC1, TM9, B4, BF2, BF3).

Model runs get **only** these tools (no Bash, no web fetch, no JavaScript evaluation).
Each run receives a per-job token (:class:`JobTokenClaims`) scoped to one member and
one opportunity; it expires when the run ends (TM9). Every input model forbids extra
fields and is validated before a handler runs (S3).

Secrets never come back: ``fill_credential`` and ``fill_otp`` type into the browser
inside the engine and return only a status (SEC1, B4).

The spine module owns the MCP server and the :class:`ToolRegistry`; the browser, mail,
outreach and resume modules register handlers for the tools they implement.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Protocol, Self, runtime_checkable

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

from ._base import ContractModel, FrozenContractModel, Identifier, MemberId, OpportunityId, utc_now
from .errors import GateRefusalCode
from .jobs import ParkReason, PortalKind
from .policy import SideEffectKind
from .resume import Answer, ScreeningQuestion

__all__ = [
    "MODEL_PARK_REASONS",
    "TOOL_SPECS",
    "ActAction",
    "ActInput",
    "ActOutput",
    "CredentialField",
    "ElementTarget",
    "EmptyInput",
    "EvidenceKind",
    "EvidenceRef",
    "ExtractInput",
    "ExtractOutput",
    "FillCredentialInput",
    "FillOtpInput",
    "FillOtpOutput",
    "FillOtpStatus",
    "GetJobOutput",
    "JobTokenClaims",
    "LookupAnswerInput",
    "LookupAnswerOutput",
    "ObserveInput",
    "ObserveOutput",
    "ObserveScreenshotInput",
    "ObserveScreenshotOutput",
    "OtpChannel",
    "OtpKind",
    "ParkJobInput",
    "SendEmailInput",
    "SendEmailOutput",
    "SendStatus",
    "SnapshotNode",
    "SubmitApplicationInput",
    "SubmitApplicationOutput",
    "SubmitStatus",
    "ToolContext",
    "ToolHandler",
    "ToolName",
    "ToolOk",
    "ToolRegistry",
    "ToolSpec",
    "UploadArtifact",
    "model_park_reason",
]


class ToolName(StrEnum):
    """Every engine MCP tool a model run can be granted (ADR-0003, ADR-0005)."""

    GET_JOB = "get_job"
    OBSERVE = "observe"
    OBSERVE_SCREENSHOT = "observe_screenshot"
    ACT = "act"
    EXTRACT = "extract"
    FILL_CREDENTIAL = "fill_credential"
    FILL_OTP = "fill_otp"
    LOOKUP_ANSWER = "lookup_answer"
    SUBMIT_APPLICATION = "submit_application"
    PARK_JOB = "park_job"
    SEND_EMAIL = "send_email"


ElementTarget = Annotated[str, StringConstraints(min_length=1, max_length=512)]
"""An element: an ``observe`` ref such as ``"e12"``, or (tier-1 adapters only) a
Playwright selector prefixed ``css=``, ``role=`` or ``text=``. Model-facing tool calls
should use refs."""


# --------------------------------------------------------------------------- shared


class EmptyInput(ContractModel):
    """Input of tools that take no arguments."""


class ToolOk(ContractModel):
    """Generic status output. Never carries secrets (SEC1)."""

    ok: bool
    detail: str = ""


class EvidenceKind(StrEnum):
    """Evidence types captured per application (BF3, PV6)."""

    SCREENSHOT = "screenshot"
    PAGE_HTML = "page_html"
    STEP_TRACE = "step_trace"
    CONFIRMATION = "confirmation"


class EvidenceRef(ContractModel):
    """A stored evidence file with secrets masked (BF3, PV6, C10)."""

    kind: EvidenceKind
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str = ""
    masked: bool = True
    captured_at: AwareDatetime = Field(default_factory=utc_now)


# --------------------------------------------------------------------------- get_job


class GetJobOutput(ContractModel):
    """What an apply run needs to know about its one job (ADR-0007: nothing else)."""

    opportunity_id: OpportunityId
    title: str
    company: str
    apply_url: str
    portal: PortalKind
    allowed_hosts: list[str] = Field(
        description=(
            "Navigation and typing are pinned here. Each host also covers its subdomains "
            "(example.jobs covers passport.example.jobs)."
        )
    )
    playbook: str | None = Field(default=None, description="Skill name of the portal playbook.")
    resume_available: bool = True
    cover_letter_available: bool = False
    dry_run: bool = False
    found_on: str | None = Field(
        default=None,
        description=(
            "Where the engine found this job (LinkedIn, Indeed, the company website): what "
            "lookup_answer gives for 'How did you hear about us?'."
        ),
    )
    country: str | None = Field(
        default=None,
        description=(
            "ISO country of the job's location when the engine knows it: lookup_answer "
            "answers country-specific questions (work rights, pay) for this country."
        ),
    )


# --------------------------------------------------------------------------- tier 2 browser


class ObserveInput(ContractModel):
    """Input of ``observe``: an accessibility snapshot of the current page."""

    max_nodes: int = Field(default=400, ge=1, le=2000)


class SnapshotNode(ContractModel):
    """One accessible element in an ``observe`` snapshot. Names are untrusted page text."""

    ref: str = Field(pattern=r"^e\d+$")
    role: str
    name: str = ""
    value: str | None = None
    required: bool = False
    disabled: bool = False
    checked: bool | None = None
    options: list[str] = Field(default_factory=list[str])
    depth: int = Field(default=0, ge=0)
    submit_like: bool = Field(
        default=False,
        description="The gate treats this control as Submit; only submit_application may press it.",
    )


class ObserveOutput(ContractModel):
    """Output of ``observe``. All text is untrusted page content (S3)."""

    url: str
    title: str = ""
    nodes: list[SnapshotNode] = Field(default_factory=list[SnapshotNode])
    truncated: bool = False


class ObserveScreenshotInput(ContractModel):
    """Input of ``observe_screenshot``: an image of the current viewport, or of one
    element when ``target`` is an ``observe`` ref."""

    target: ElementTarget | None = Field(
        default=None, description="An observe ref (e12) to capture only that element."
    )


class ObserveScreenshotOutput(ContractModel):
    """Output of ``observe_screenshot``. The image reaches the model as an image block,
    never as text; whatever it shows is untrusted page content (S3). Password and
    one-time-code fields and frames from other sites are blanked out (SEC1)."""

    url: str
    title: str = ""
    media_type: str = "image/jpeg"
    width: int = Field(ge=1, description="Image width in pixels.")
    height: int = Field(ge=1, description="Image height in pixels.")
    element: bool = Field(
        default=False, description="True when only the target element was captured."
    )
    image_base64: str = Field(
        default="",
        description="The image (base64); the tool server sends it as an image block.",
    )


class ActAction(StrEnum):
    """Single actions ``act`` can perform. There is no key-press and no script action:
    Enter is never sent in form fields and no JavaScript is evaluated (ADR-0005).

    ``click_at`` clicks the element at a point of the last full-page
    ``observe_screenshot`` image: the engine finds the element there and clicks it
    exactly as ``click`` would (same Submit gate)."""

    CLICK = "click"
    CLICK_AT = "click_at"
    TYPE = "type"
    SELECT = "select"
    CHECK = "check"
    UNCHECK = "uncheck"
    UPLOAD = "upload"
    SCROLL = "scroll"


class UploadArtifact(StrEnum):
    """Files a run may upload: named artifacts, never arbitrary paths (S3)."""

    RESUME = "resume"
    COVER_LETTER = "cover_letter"


class ActInput(ContractModel):
    """Input of ``act``: one click, type, select, check, upload or scroll (ADR-0005)."""

    target: ElementTarget | None = Field(
        default=None, description="The element (an observe ref); not used by click_at."
    )
    action: ActAction
    value: str | None = Field(default=None, max_length=10_000)
    artifact: UploadArtifact | None = None
    x: int | None = Field(
        default=None,
        ge=0,
        le=10_000,
        description="click_at only: pixel column in the last full-page observe_screenshot.",
    )
    y: int | None = Field(
        default=None,
        ge=0,
        le=10_000,
        description="click_at only: pixel row in the last full-page observe_screenshot.",
    )

    @model_validator(mode="after")
    def _arguments(self) -> Self:
        point = self.action is ActAction.CLICK_AT
        if point and (self.x is None or self.y is None or self.target is not None):
            msg = "click_at needs x and y and takes no target"
            raise ValueError(msg)
        if not point and (self.target is None or self.x is not None or self.y is not None):
            msg = f"{self.action.value} needs a target and takes no x or y"
            raise ValueError(msg)
        needs_value = {ActAction.TYPE, ActAction.SELECT}
        if self.action in needs_value and self.value is None:
            msg = f"{self.action.value} needs a value"
            raise ValueError(msg)
        if self.action not in needs_value and self.value is not None:
            msg = f"{self.action.value} takes no value"
            raise ValueError(msg)
        if (self.action is ActAction.UPLOAD) != (self.artifact is not None):
            msg = "artifact is required for upload and only allowed for upload"
            raise ValueError(msg)
        return self


class ActOutput(ContractModel):
    """Output of ``act``. ``refused`` set means the gate blocked it (ADR-0005).

    After every act the BF2 backstop runs: ``confirmation_detected`` with
    ``submitted_unplanned`` means a non-Submit control submitted the form; the
    opportunity is then marked ``submitted_unplanned`` and its key consumed.
    """

    ok: bool
    refused: GateRefusalCode | None = None
    detail: str = ""
    url: str = ""
    navigated: bool = False
    page_changed: bool = Field(default=True, description="False feeds stuck detection (BF6).")
    confirmation_detected: bool = False
    submitted_unplanned: bool = False
    blockers: list[str] = Field(
        default_factory=list[str],
        description=(
            "After a click on a step button (Next, Continue) that left the form on the same "
            "step: the fields the page marks as missing or invalid and its error messages, "
            "as 'label: message'. Untrusted page text; fill these (lookup_answer for "
            "questions) or park_job, then try the step again."
        ),
    )


class ExtractInput(ContractModel):
    """Input of ``extract``: structured fields from the current page."""

    json_schema: dict[str, JsonValue] = Field(description="JSON schema of the wanted fields.")
    instruction: str = Field(default="", max_length=2000)


class ExtractOutput(ContractModel):
    """Output of ``extract``. Values are untrusted page content (S3)."""

    data: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    missing: list[str] = Field(default_factory=list[str])


# --------------------------------------------------------------------------- secrets


class CredentialField(StrEnum):
    """Which part of the portal account to type (B5, SEC1)."""

    USERNAME = "username"
    EMAIL = "email"
    PASSWORD = "password"  # noqa: S105 - an enum label, not a secret


class FillCredentialInput(ContractModel):
    """Input of ``fill_credential``: the engine types the secret itself (SEC1, B5)."""

    target: ElementTarget
    field: CredentialField


class OtpKind(StrEnum):
    """What the portal sent by email (B4)."""

    CODE = "code"
    LINK = "link"


class OtpChannel(StrEnum):
    """Where the code comes from (B4, B5)."""

    EMAIL = "email"
    SMS = "sms"
    AUTHENTICATOR = "authenticator"


class FillOtpInput(ContractModel):
    """Input of ``fill_otp``: the engine fetches the code from the expected sender within
    a short window (at most 2 reads) and types it; the model never sees it (B4, BF4).
    ``channel`` says where it comes from: the member's mailbox (a code or a link), a
    text message to the member's phone, or the authenticator key the member kept for
    the site's account; the last two are codes only."""

    target: ElementTarget | None = Field(
        default=None, description="Code field; None for a verification link."
    )
    kind: OtpKind = OtpKind.CODE
    channel: OtpChannel = Field(
        default=OtpChannel.EMAIL,
        description="email, sms (texted to the phone) or authenticator (an authenticator app).",
    )

    @model_validator(mode="after")
    def _target_for_code(self) -> Self:
        if self.kind is OtpKind.CODE and self.target is None:
            msg = "a code OTP needs the target field"
            raise ValueError(msg)
        if self.channel is not OtpChannel.EMAIL and self.kind is not OtpKind.CODE:
            msg = "only an e-mail can carry a link; sms and authenticator give codes"
            raise ValueError(msg)
        return self


class FillOtpStatus(StrEnum):
    """Outcome of ``fill_otp`` (BF4)."""

    FILLED = "filled"
    LINK_OPENED = "link_opened"
    NOT_FOUND = "not_found"
    REFUSED = "refused"


class FillOtpOutput(ContractModel):
    """Output of ``fill_otp``. Never contains the code or link (SEC1, B4)."""

    status: FillOtpStatus
    reads_used: int = Field(ge=0, le=2)
    detail: str = ""


# --------------------------------------------------------------------------- answers, park


class LookupAnswerInput(ContractModel):
    """Input of ``lookup_answer`` (ON8, BF10)."""

    question: ScreeningQuestion
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")


class LookupAnswerOutput(ContractModel):
    """Output of ``lookup_answer``: no answer means park, never guess (BF11)."""

    found: bool
    answer: Answer | None = None

    @model_validator(mode="after")
    def _found_iff_answer(self) -> Self:
        if self.found != (self.answer is not None):
            msg = "found must be True exactly when an answer is given"
            raise ValueError(msg)
        return self


MODEL_PARK_REASONS: frozenset[ParkReason] = frozenset(
    {
        ParkReason.CAPTCHA,
        ParkReason.BOT_WALL,
        ParkReason.TWO_FACTOR,
        ParkReason.SIGN_IN_REQUIRED,
        ParkReason.ACCOUNT_WARNING,
        ParkReason.NEEDS_ANSWER,
        ParkReason.NEEDS_CODE,
        ParkReason.LOW_CONFIDENCE,
        ParkReason.SENSITIVE_FIELD,
        ParkReason.ID_UPLOAD_APPROVAL,
        ParkReason.LOCATION_UNKNOWN,
        ParkReason.UPLOAD_BLOCKED,
        ParkReason.STUCK,
        ParkReason.OTHER,
    }
)
"""The park reasons a model run may give ``park_job`` (S3, H7): what it can see on the
page. The rest are engine-only, because the engine acts on them or only it can know
them: ``token_invalid`` pauses every module, ``adapter_failed`` and ``selector_broken``
count towards the R4 auto-pause, ``budget_exceeded`` and ``unconfirmed_submit`` are
the engine's own findings, and the outreach reasons belong to another module."""


def model_park_reason(reason: ParkReason) -> ParkReason:
    """``reason`` when a model run may give it, else ``low_confidence`` (S3, H7)."""
    return reason if reason in MODEL_PARK_REASONS else ParkReason.LOW_CONFIDENCE


class ParkJobInput(ContractModel):
    """Input of ``park_job``: the run hands the job to the member (E2, BF11, B6).

    ``reason`` and ``detail`` are the model's (untrusted): the handler maps a reason
    outside :data:`MODEL_PARK_REASONS` to ``low_confidence``, and the detail reaches
    the member labelled as unverified. Engine-observed parks never use this model."""

    reason: ParkReason
    detail: str = Field(default="", max_length=2000)
    question: ScreeningQuestion | None = None


# --------------------------------------------------------------------------- submit, send


class SubmitApplicationInput(ContractModel):
    """Input of ``submit_application``: the only way to press Submit (ADR-0005, R1)."""

    target: ElementTarget


class SubmitStatus(StrEnum):
    """Outcome of ``submit_application`` (BF2, A6)."""

    SUBMITTED = "submitted"
    UNKNOWN = "unknown"
    REFUSED = "refused"
    DRY_RUN = "dry_run"


class SubmitApplicationOutput(ContractModel):
    """Output of ``submit_application``. ``submitted`` only on a detected confirmation
    URL or text (BF2); a form still on screen is ``unknown``."""

    status: SubmitStatus
    refusal: str | None = Field(
        default=None, description="A GateRefusalCode or PolicyRefusal value when refused."
    )
    detail: str = ""
    confirmation_url: str | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list[EvidenceRef])


class SendEmailInput(ContractModel):
    """Input of ``send_email``: only to a verified contact on this opportunity's
    allowlist, within caps, idempotent (ADR-0006, O4, S3, S6)."""

    contact_id: Identifier
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20_000)
    follow_up: bool = False


class SendStatus(StrEnum):
    """Outcome of a send (O4, R1)."""

    SENT = "sent"
    DUPLICATE = "duplicate"
    REFUSED = "refused"
    FAILED = "failed"
    DRY_RUN = "dry_run"


class SendEmailOutput(ContractModel):
    """Output of ``send_email``."""

    status: SendStatus
    message_id: str | None = None
    detail: str = ""


# --------------------------------------------------------------------------- specs


class ToolSpec(ContractModel):
    """Static description of one tool: models, side effect and whether it needs a browser."""

    name: ToolName
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    side_effect: SideEffectKind | None = None
    needs_browser: bool = False


TOOL_SPECS: dict[ToolName, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            name=ToolName.GET_JOB,
            description="Describe the one job this run works on.",
            input_model=EmptyInput,
            output_model=GetJobOutput,
        ),
        ToolSpec(
            name=ToolName.OBSERVE,
            description="Accessibility snapshot of the current page with element refs.",
            input_model=ObserveInput,
            output_model=ObserveOutput,
            needs_browser=True,
        ),
        ToolSpec(
            name=ToolName.OBSERVE_SCREENSHOT,
            description=(
                "An image of the current page (or of one element by its observe ref), for "
                "what the snapshot does not explain: date pickers, custom widgets, buttons "
                "that do not respond, overlays. Secret fields are blanked out."
            ),
            input_model=ObserveScreenshotInput,
            output_model=ObserveScreenshotOutput,
            needs_browser=True,
        ),
        ToolSpec(
            name=ToolName.ACT,
            description=(
                "One click/type/select/check/upload/scroll, or click_at x,y on the last "
                "observe_screenshot image; Submit controls are refused. type on a date "
                "field or date picker sets the date in the field's own format or calendar."
            ),
            input_model=ActInput,
            output_model=ActOutput,
            needs_browser=True,
        ),
        ToolSpec(
            name=ToolName.EXTRACT,
            description="Extract structured fields from the current page.",
            input_model=ExtractInput,
            output_model=ExtractOutput,
            needs_browser=True,
        ),
        ToolSpec(
            name=ToolName.FILL_CREDENTIAL,
            description="Type the portal username or password; the secret is never returned.",
            input_model=FillCredentialInput,
            output_model=ToolOk,
            side_effect=SideEffectKind.FILL_CREDENTIAL,
            needs_browser=True,
        ),
        ToolSpec(
            name=ToolName.FILL_OTP,
            description=(
                "Enter a one-time code the page asks for; never returned. channel: email "
                "(a code or link the site e-mailed), sms (a code texted to the phone) or "
                "authenticator (a code from an authenticator app)."
            ),
            input_model=FillOtpInput,
            output_model=FillOtpOutput,
            side_effect=SideEffectKind.FETCH_OTP,
            needs_browser=True,
        ),
        ToolSpec(
            name=ToolName.LOOKUP_ANSWER,
            description="Answer a screening question from the member's saved answers.",
            input_model=LookupAnswerInput,
            output_model=LookupAnswerOutput,
        ),
        ToolSpec(
            name=ToolName.SUBMIT_APPLICATION,
            description="Press Submit through the gate (idempotency, caps, kill switch, evidence).",
            input_model=SubmitApplicationInput,
            output_model=SubmitApplicationOutput,
            side_effect=SideEffectKind.SUBMIT_APPLICATION,
            needs_browser=True,
        ),
        ToolSpec(
            name=ToolName.PARK_JOB,
            description="Park the job for the member with a reason.",
            input_model=ParkJobInput,
            output_model=ToolOk,
        ),
        ToolSpec(
            name=ToolName.SEND_EMAIL,
            description="Send one email to a verified, allowlisted contact of this opportunity.",
            input_model=SendEmailInput,
            output_model=SendEmailOutput,
            side_effect=SideEffectKind.SEND_EMAIL,
        ),
    )
}
"""The spec of every :class:`ToolName`."""


# --------------------------------------------------------------------------- tokens, registry


class JobTokenClaims(FrozenContractModel, frozen=True):
    """Claims of a per-job tool token: one member, one opportunity, a tool list, an
    expiry (ADR-0007, TM9). The token itself is an opaque random secret."""

    token_id: Identifier
    member_id: MemberId
    opportunity_id: OpportunityId | None = None
    tools: frozenset[ToolName]
    issued_at: AwareDatetime = Field(default_factory=utc_now)
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def _expiry_after_issue(self) -> Self:
        if self.expires_at <= self.issued_at:
            msg = "expires_at must be after issued_at"
            raise ValueError(msg)
        return self

    def is_expired(self, now: AwareDatetime | None = None) -> bool:
        """True once the token may no longer be used."""
        return (now or utc_now()) >= self.expires_at

    def allows(self, tool: ToolName, now: AwareDatetime | None = None) -> bool:
        """True when ``tool`` is granted and the token has not expired."""
        return tool in self.tools and not self.is_expired(now)


class ToolContext(ContractModel):
    """What a handler knows about the calling run: the verified token claims."""

    claims: JobTokenClaims
    request_id: str = ""


@runtime_checkable
class ToolHandler[I: BaseModel, O: BaseModel](Protocol):
    """Implements one tool. Called only after token and input validation."""

    async def __call__(self, ctx: ToolContext, args: I, /) -> O:
        """Handle one call for ``ctx.claims.member_id`` only (TM2)."""
        ...


@runtime_checkable
class ToolRegistry(Protocol):
    """Maps tool names to handlers; modules register, the MCP server dispatches."""

    def register[I: BaseModel, O: BaseModel](
        self, name: ToolName, handler: ToolHandler[I, O]
    ) -> None:
        """Register the handler for ``name``; registering a name twice is an error."""
        ...

    def names(self) -> frozenset[ToolName]:
        """Names with a registered handler."""
        ...

    async def call(
        self, ctx: ToolContext, name: ToolName, arguments: Mapping[str, JsonValue]
    ) -> dict[str, JsonValue]:
        """Check ``ctx.claims`` allows ``name``, validate ``arguments`` against the input
        model, run the handler, audit the call and return the JSON-safe output.
        Raises :class:`~snoozehire.contracts.errors.ToolAuthError` when not allowed."""
        ...
