"""Contract tests for source and apply adapters (X1, X2, X5, BF2, BF16, ADR-0005).

The dummy implementations double as a worked example for adapter authors: assigning
them to protocol-typed names makes pyright check structural conformance.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    AdapterProposal,
    ApplyAdapter,
    ApplyContext,
    ApplyJob,
    ApplyOutcome,
    ApplySession,
    ApplyStatus,
    DiscoveryResult,
    DiscoveryStatus,
    FillReport,
    SearchQuery,
    SourceAdapter,
    SourceContext,
)
from snoozehire.contracts.errors import DomainNotAllowed, FailureKind, GateRefusalCode
from snoozehire.contracts.jobs import JobPosting, ParkInfo, ParkReason, PortalKind, SourceKind
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact, ScreeningQuestion
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    ActOutput,
    EvidenceKind,
    EvidenceRef,
    ExtractInput,
    ExtractOutput,
    FillCredentialInput,
    FillOtpInput,
    FillOtpOutput,
    FillOtpStatus,
    ObserveInput,
    ObserveOutput,
    SnapshotNode,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
    ToolOk,
)
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider

SHA = "0" * 64


class ScriptedSession:
    """A fake gated session: refuses submit-like refs in act, pins one host."""

    def __init__(self, host: str) -> None:
        self._host = host
        self._url = f"http://{host}/apply"
        self.submits = 0

    @property
    def member_id(self) -> str:
        return "asha"

    @property
    def opportunity_id(self) -> str:
        return "opp-1"

    async def current_url(self) -> str:
        return self._url

    async def goto(self, url: str) -> None:
        if f"//{self._host}/" not in url:
            raise DomainNotAllowed(url)
        self._url = url

    async def html(self) -> str:
        return "<form><input name=email><button type=submit>Submit</button></form>"

    async def observe(self, request: ObserveInput) -> ObserveOutput:
        del request
        return ObserveOutput(
            url=self._url,
            nodes=[
                SnapshotNode(ref="e1", role="textbox", name="Email", required=True),
                SnapshotNode(ref="e2", role="button", name="Submit", submit_like=True),
            ],
        )

    async def act(self, request: ActInput) -> ActOutput:
        if request.target == "e2":
            return ActOutput(ok=False, refused=GateRefusalCode.SUBMIT_LIKE_CONTROL, url=self._url)
        return ActOutput(ok=True, url=self._url)

    async def extract(self, request: ExtractInput) -> ExtractOutput:
        del request
        return ExtractOutput(data={"title": "Backend Engineer II"})

    async def fill_credential(self, request: FillCredentialInput) -> ToolOk:
        del request
        return ToolOk(ok=True)

    async def fill_otp(self, request: FillOtpInput) -> FillOtpOutput:
        del request
        return FillOtpOutput(status=FillOtpStatus.FILLED, reads_used=1)

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        del request
        self.submits += 1
        return SubmitApplicationOutput(
            status=SubmitStatus.SUBMITTED, confirmation_url=f"http://{self._host}/thanks"
        )

    async def save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        return EvidenceRef(kind=kind, path=f"evidence/{label}.png", sha256=SHA, label=label)


class DummyAdapter:
    """A minimal tier-1 adapter for the testbed portal."""

    @property
    def name(self) -> str:
        return "dummy_testbed"

    @property
    def portal(self) -> PortalKind:
        return PortalKind.TESTBED

    @property
    def contract_version(self) -> str:
        return CONTRACT_VERSION

    def detect(self, url: str, html: str | None = None) -> float:
        del html
        return 1.0 if "127.0.0.1" in url else 0.0

    async def fill(self, ctx: ApplyContext) -> FillReport:
        question = ScreeningQuestion(text="Notice period", key="notice period")
        answer = await ctx.answers.answer(question)
        if answer is None:
            return FillReport(unanswered=[question])
        await ctx.session.act(ActInput(target="e1", action=ActAction.TYPE, value=str(answer.value)))
        return FillReport(fields_filled=1, ready_to_submit=True)

    async def submit(self, ctx: ApplyContext) -> ApplyOutcome:
        result = await ctx.session.submit_application(SubmitApplicationInput(target="e2"))
        if result.status is SubmitStatus.SUBMITTED:
            return ApplyOutcome(
                status=ApplyStatus.SUBMITTED, confirmation_url=result.confirmation_url
            )
        return ApplyOutcome(status=ApplyStatus.UNKNOWN, reason=result.detail)

    async def verify(self, ctx: ApplyContext) -> ApplyOutcome:
        url = await ctx.session.current_url()
        return ApplyOutcome(status=ApplyStatus.UNKNOWN, reason=f"no confirmation on {url}")


class DummySource:
    """A source that always reports a block, never zero results (BF16)."""

    @property
    def name(self) -> str:
        return "dummy_source"

    @property
    def kind(self) -> SourceKind:
        return SourceKind.TESTBED

    @property
    def contract_version(self) -> str:
        return CONTRACT_VERSION

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        del query, ctx
        return DiscoveryResult(source=self.name, status=DiscoveryStatus.BLOCKED, detail="403")


def _job(sample_posting: JobPosting) -> ApplyJob:
    return ApplyJob(
        member_id="asha",
        opportunity_id="opp-1",
        posting=sample_posting,
        apply_url="http://127.0.0.1:8000/apply",
        portal=PortalKind.TESTBED,
        allowed_hosts=["127.0.0.1:8000"],
        idempotency_key=IdempotencyKey.for_submit("asha", "opp-1"),
        resume=ResumeArtifact(path="resume.pdf", sha256=SHA, format=OutputFormat.PDF, page_count=1),
    )


def test_contract_version_is_semver_like() -> None:
    major, minor = CONTRACT_VERSION.split(".")
    assert major.isdigit()
    assert minor.isdigit()


async def test_apply_adapter_flow(sample_posting: JobPosting) -> None:
    adapter: ApplyAdapter = DummyAdapter()
    session: ApplySession = ScriptedSession("127.0.0.1:8000")
    assert isinstance(adapter, ApplyAdapter)
    assert isinstance(session, ApplySession)
    ctx = ApplyContext(
        job=_job(sample_posting),
        session=session,
        answers=StaticAnswerProvider({"notice period": "30 days"}),
        policy=InMemoryPolicy(),
    )
    assert adapter.detect(ctx.job.apply_url) == 1.0
    report = await adapter.fill(ctx)
    assert report.ready_to_submit
    outcome = await adapter.submit(ctx)
    assert outcome.status is ApplyStatus.SUBMITTED
    refused = await session.act(ActInput(target="e2", action=ActAction.CLICK))
    assert refused.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    with pytest.raises(DomainNotAllowed):
        await session.goto("http://evil.example/steal")


async def test_unanswered_question_is_not_ready(sample_posting: JobPosting) -> None:
    ctx = ApplyContext(
        job=_job(sample_posting),
        session=ScriptedSession("127.0.0.1:8000"),
        answers=StaticAnswerProvider({}),
        policy=InMemoryPolicy(),
    )
    report = await DummyAdapter().fill(ctx)
    assert not report.ready_to_submit
    assert report.unanswered


async def test_source_adapter_reports_blocked() -> None:
    source: SourceAdapter = DummySource()
    ctx = SourceContext(member_id="asha", policy=InMemoryPolicy(), now=datetime.now(UTC))
    result = await source.discover(SearchQuery(name="q", keywords=["backend"]), ctx)
    assert result.status is DiscoveryStatus.BLOCKED
    assert result.postings == []


class TestOutcomeRules:
    def test_submitted_needs_confirmation(self) -> None:
        with pytest.raises(ValidationError, match="BF2"):
            ApplyOutcome(status=ApplyStatus.SUBMITTED)
        ApplyOutcome(status=ApplyStatus.SUBMITTED_UNPLANNED, confirmation_text="Thank you")

    def test_parked_needs_park_info(self) -> None:
        with pytest.raises(ValidationError):
            ApplyOutcome(status=ApplyStatus.PARKED)
        with pytest.raises(ValidationError):
            ApplyOutcome(status=ApplyStatus.UNKNOWN, park=ParkInfo(reason=ParkReason.CAPTCHA))
        ApplyOutcome(status=ApplyStatus.PARKED, park=ParkInfo(reason=ParkReason.CAPTCHA))

    def test_failed_needs_failure_kind(self) -> None:
        with pytest.raises(ValidationError, match="BF9"):
            ApplyOutcome(status=ApplyStatus.FAILED)
        ApplyOutcome(status=ApplyStatus.FAILED, failure=FailureKind.RETRIABLE)

    def test_fill_report_ready_must_be_clean(self) -> None:
        with pytest.raises(ValidationError):
            FillReport(ready_to_submit=True, park=ParkInfo(reason=ParkReason.SENSITIVE_FIELD))

    def test_zero_results_carry_no_postings(self, sample_posting: JobPosting) -> None:
        with pytest.raises(ValidationError):
            DiscoveryResult(
                source="s", status=DiscoveryStatus.ZERO_RESULTS, postings=[sample_posting]
            )

    def test_job_requires_pinned_hosts(self, sample_posting: JobPosting) -> None:
        with pytest.raises(ValidationError):
            ApplyJob.model_validate(_job(sample_posting).model_dump() | {"allowed_hosts": []})


def test_adapter_proposal_defaults_to_proposed() -> None:
    proposal = AdapterProposal(
        id="p-1",
        member_id="asha",
        adapter="acme",
        portal_host="jobs.example.com",
        diff="--- a\n+++ b\n",
    )
    assert proposal.status.value == "proposed"
