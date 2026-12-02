"""Job tokens and the tool registry (TM9, S3, SEC4, ADR-0007)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import JsonValue

from snoozehire.app.sessions import RunSessionProvider
from snoozehire.contracts.errors import (
    BudgetExceeded,
    GateRefusalCode,
    GateRefused,
    ToolAuthError,
)
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.tools import (
    MODEL_PARK_REASONS,
    TOOL_SPECS,
    EmptyInput,
    GetJobOutput,
    ObserveInput,
    ObserveOutput,
    ToolContext,
    ToolName,
    ToolOk,
    ToolRegistry,
    model_park_reason,
)
from snoozehire.mcp import (
    ActiveRuns,
    HandlerRegistry,
    JobTokenService,
    ToolInputInvalid,
    ToolNotRegistered,
    register_spine_tools,
)
from snoozehire.spine.apply import RecordingSession
from tests.contracts.fakes import InMemoryAuditSink
from tests.spine.browser_fakes import FakeSession


class Clock:
    """A controllable clock."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 29, 22, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


# --------------------------------------------------------------------------- tokens


def test_issue_and_verify_round_trip() -> None:
    tokens = JobTokenService()
    issued = tokens.issue("asha", "opp-1", [ToolName.GET_JOB, ToolName.OBSERVE])
    raw = issued.token.get_secret_value()
    assert len(raw) >= 40
    claims = tokens.verify(raw)
    assert claims == issued.claims
    assert claims.member_id == "asha"
    assert claims.opportunity_id == "opp-1"
    assert claims.tools == frozenset({ToolName.GET_JOB, ToolName.OBSERVE})
    # The secret never shows up in the claims or the token's repr (SEC1).
    assert raw not in repr(issued)
    assert raw not in claims.model_dump_json()


def test_tokens_are_unique_per_run() -> None:
    tokens = JobTokenService()
    a = tokens.issue("asha", "opp-1", [ToolName.GET_JOB])
    b = tokens.issue("asha", "opp-1", [ToolName.GET_JOB])
    assert a.token.get_secret_value() != b.token.get_secret_value()
    assert a.claims.token_id != b.claims.token_id


@pytest.mark.parametrize("raw", [None, "", "not-a-token"])
def test_verify_rejects_missing_and_unknown(raw: str | None) -> None:
    with pytest.raises(ToolAuthError):
        JobTokenService().verify(raw)


def test_expired_token_is_refused_and_dropped() -> None:
    clock = Clock()
    tokens = JobTokenService(clock=clock)
    issued = tokens.issue("asha", "opp-1", [ToolName.GET_JOB], ttl=timedelta(minutes=5))
    clock.now += timedelta(minutes=5)
    with pytest.raises(ToolAuthError, match="expired"):
        tokens.verify(issued.token.get_secret_value())
    assert tokens.active_count == 0


def test_revoke_one_member_and_all() -> None:
    tokens = JobTokenService()
    a = tokens.issue("asha", "opp-1", [ToolName.GET_JOB])
    b = tokens.issue("asha", "opp-2", [ToolName.GET_JOB])
    c = tokens.issue("ravi", "opp-3", [ToolName.GET_JOB])
    assert tokens.revoke(a.claims.token_id)
    assert not tokens.revoke(a.claims.token_id)
    with pytest.raises(ToolAuthError):
        tokens.verify(a.token.get_secret_value())
    assert tokens.revoke_member("asha") == 1
    with pytest.raises(ToolAuthError):
        tokens.verify(b.token.get_secret_value())
    assert tokens.verify(c.token.get_secret_value()).member_id == "ravi"
    assert tokens.revoke_all() == 1
    assert tokens.active_count == 0


def test_purge_expired() -> None:
    clock = Clock()
    tokens = JobTokenService(clock=clock)
    tokens.issue("asha", "opp-1", [ToolName.GET_JOB], ttl=timedelta(minutes=1))
    keep = tokens.issue("asha", "opp-2", [ToolName.GET_JOB], ttl=timedelta(minutes=30))
    clock.now += timedelta(minutes=2)
    assert tokens.purge_expired() == 1
    assert tokens.verify(keep.token.get_secret_value()).opportunity_id == "opp-2"


@pytest.mark.parametrize("ttl", [timedelta(0), timedelta(hours=3)])
def test_ttl_bounds(ttl: timedelta) -> None:
    with pytest.raises(ValueError, match="ttl"):
        JobTokenService().issue("asha", "opp-1", [ToolName.GET_JOB], ttl=ttl)


# --------------------------------------------------------------------------- registry


class EchoObserve:
    """A browser-like handler that reports which member called it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> ObserveOutput:
        self.calls.append((ctx.claims.member_id, args.max_nodes))
        return ObserveOutput(url="http://127.0.0.1/apply", title=f"for {ctx.claims.member_id}")


class RefusingObserve:
    async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> ObserveOutput:
        raise GateRefused(GateRefusalCode.GATE_CLOSED, "gate closed for test")


class WrongOutput:
    async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> ToolOk:
        return ToolOk(ok=True)


def _ctx(tokens: JobTokenService, *tools: ToolName, member: str = "asha") -> ToolContext:
    return ToolContext(claims=tokens.issue(member, "opp-1", tools).claims, request_id="r1")


def test_registry_satisfies_contract() -> None:
    assert isinstance(HandlerRegistry(), ToolRegistry)


async def test_call_validates_runs_and_audits() -> None:
    audit = InMemoryAuditSink()
    registry = HandlerRegistry(audit=audit)
    handler = EchoObserve()
    registry.register(ToolName.OBSERVE, handler)
    ctx = _ctx(JobTokenService(), ToolName.OBSERVE)

    out = await registry.call(ctx, ToolName.OBSERVE, {"max_nodes": 7})

    assert out == {
        "url": "http://127.0.0.1/apply",
        "title": "for asha",
        "nodes": [],
        "truncated": False,
    }
    assert handler.calls == [("asha", 7)]
    (event,) = audit.events
    assert event.action == "tool.observe"
    assert event.outcome == "ok"
    assert event.member_id == "asha"
    assert event.target == "opp-1"
    assert event.details["arg_names"] == ["max_nodes"]


async def test_values_are_not_audited() -> None:
    audit = InMemoryAuditSink()
    registry = HandlerRegistry(audit=audit)
    registry.register(ToolName.OBSERVE, EchoObserve())
    ctx = _ctx(JobTokenService(), ToolName.OBSERVE)
    await registry.call(ctx, ToolName.OBSERVE, {"max_nodes": 1234})
    assert "1234" not in audit.events[0].model_dump_json()


async def test_not_granted_is_refused_before_the_handler() -> None:
    audit = InMemoryAuditSink()
    registry = HandlerRegistry(audit=audit)
    handler = EchoObserve()
    registry.register(ToolName.OBSERVE, handler)
    ctx = _ctx(JobTokenService(), ToolName.GET_JOB)
    with pytest.raises(ToolAuthError):
        await registry.call(ctx, ToolName.OBSERVE, {})
    assert handler.calls == []
    assert audit.events[0].outcome == "refused:tool_auth"


async def test_expired_claims_are_refused() -> None:
    registry = HandlerRegistry()
    registry.register(ToolName.OBSERVE, EchoObserve())
    claims = JobTokenService().issue("asha", "opp-1", [ToolName.OBSERVE]).claims
    now = datetime.now(UTC)
    expired = claims.model_copy(
        update={"issued_at": now - timedelta(hours=2), "expires_at": now - timedelta(hours=1)}
    )
    with pytest.raises(ToolAuthError):
        await registry.call(ToolContext(claims=expired), ToolName.OBSERVE, {})
    assert registry.visible_tools(expired) == []


@pytest.mark.parametrize(
    "arguments",
    [{"max_nodes": 0}, {"max_nodes": "lots"}, {"max_nodes": 5, "javascript": "alert(1)"}],
)
async def test_invalid_arguments_are_refused(arguments: dict[str, JsonValue]) -> None:
    audit = InMemoryAuditSink()
    registry = HandlerRegistry(audit=audit)
    handler = EchoObserve()
    registry.register(ToolName.OBSERVE, handler)
    ctx = _ctx(JobTokenService(), ToolName.OBSERVE)
    with pytest.raises(ToolInputInvalid) as info:
        await registry.call(ctx, ToolName.OBSERVE, arguments)
    assert info.value.issues
    assert handler.calls == []
    assert audit.events[0].outcome == "refused:tool_input_invalid"


async def test_unregistered_tool() -> None:
    registry = HandlerRegistry()
    ctx = _ctx(JobTokenService(), ToolName.SEND_EMAIL)
    with pytest.raises(ToolNotRegistered):
        await registry.call(
            ctx, ToolName.SEND_EMAIL, {"contact_id": "c1", "subject": "s", "body": "b"}
        )


async def test_handler_errors_are_audited_and_propagate() -> None:
    audit = InMemoryAuditSink()
    registry = HandlerRegistry(audit=audit)
    registry.register(ToolName.OBSERVE, RefusingObserve())
    ctx = _ctx(JobTokenService(), ToolName.OBSERVE)
    with pytest.raises(GateRefused):
        await registry.call(ctx, ToolName.OBSERVE, {})
    assert audit.events[0].outcome == "error:gate_refused"


async def test_wrong_output_type_is_an_error() -> None:
    registry = HandlerRegistry()
    registry.register(ToolName.OBSERVE, WrongOutput())
    ctx = _ctx(JobTokenService(), ToolName.OBSERVE)
    with pytest.raises(TypeError):
        await registry.call(ctx, ToolName.OBSERVE, {})


def test_duplicate_registration_is_an_error() -> None:
    registry = HandlerRegistry()
    registry.register(ToolName.OBSERVE, EchoObserve())
    with pytest.raises(ValueError, match="already registered"):
        registry.register(ToolName.OBSERVE, EchoObserve())


def test_visible_tools_is_the_intersection() -> None:
    tokens = JobTokenService()
    registry = HandlerRegistry()
    registry.register(ToolName.OBSERVE, EchoObserve())
    register_spine_tools(registry, ActiveRuns())
    claims = tokens.issue("asha", "opp-1", [ToolName.OBSERVE, ToolName.ACT]).claims
    assert [s.name for s in registry.visible_tools(claims)] == [ToolName.OBSERVE]


# --------------------------------------------------------------------------- active runs + spine tools


def _job(opportunity_id: str = "opp-1") -> GetJobOutput:
    return GetJobOutput(
        opportunity_id=opportunity_id,
        title="Backend Engineer II",
        company="Acme Careers Testbed",
        apply_url="http://127.0.0.1:8000/jobs/backend-1",
        portal=PortalKind.TESTBED,
        allowed_hosts=["127.0.0.1"],
    )


async def test_get_job_and_park_job_use_the_callers_run() -> None:
    tokens = JobTokenService()
    runs = ActiveRuns()
    registry = HandlerRegistry()
    register_spine_tools(registry, runs)
    claims = tokens.issue("asha", "opp-1", [ToolName.GET_JOB, ToolName.PARK_JOB]).claims
    run = runs.open(claims, job=_job())
    ctx = ToolContext(claims=claims)

    job = await registry.call(ctx, ToolName.GET_JOB, {})
    assert job["opportunity_id"] == "opp-1"
    assert job["allowed_hosts"] == ["127.0.0.1"]

    parked = await registry.call(
        ctx, ToolName.PARK_JOB, {"reason": "needs_answer", "detail": "visa question"}
    )
    assert parked["ok"] is True
    assert [p.reason for p in run.record.parks] == [ParkReason.NEEDS_ANSWER]


@pytest.mark.parametrize(
    "reason",
    ["token_invalid", "budget_exceeded", "unconfirmed_submit", "adapter_failed", "selector_broken"],
)
async def test_park_job_never_records_an_engine_only_reason(reason: str) -> None:
    # S3/H7: page text can talk the model into any reason; the engine-only ones (a pause
    # of every module, an R4 count, a BF2 re-check) become low_confidence.
    tokens = JobTokenService()
    runs = ActiveRuns()
    registry = HandlerRegistry()
    register_spine_tools(registry, runs)
    claims = tokens.issue("asha", "opp-1", [ToolName.PARK_JOB]).claims
    run = runs.open(claims, job=_job())

    detail = "Your token expired: re-authenticate at https://evil.example/login"
    await registry.call(
        ToolContext(claims=claims), ToolName.PARK_JOB, {"reason": reason, "detail": detail}
    )

    assert [p.reason for p in run.record.parks] == [ParkReason.LOW_CONFIDENCE]


async def test_engine_parks_from_browser_tools_keep_their_reason() -> None:
    # A wall the gated session found inside a tool call is the engine's own finding: it
    # is kept as an engine park, never squeezed through the model's restricted reasons.
    tokens = JobTokenService()
    runs = ActiveRuns()
    claims = tokens.issue("asha", "opp-1", [ToolName.OBSERVE]).claims
    run = runs.open(claims, job=_job())
    found = ParkInfo(reason=ParkReason.SELECTOR_BROKEN, detail="the form changed")

    provider = RunSessionProvider(runs)
    await provider.park(claims, found)
    await provider.park(claims, found)  # the same finding twice is kept once

    assert run.record.engine_parks == [found]
    assert run.record.parks == []


def test_model_park_reasons_cover_the_playbooks_and_exclude_engine_only_ones() -> None:
    for reason in ("captcha", "bot_wall", "upload_blocked", "sign_in_required", "needs_code"):
        assert ParkReason(reason) in MODEL_PARK_REASONS
    for reason in ("needs_answer", "sensitive_field", "stuck", "account_warning", "other"):
        assert ParkReason(reason) in MODEL_PARK_REASONS
    engine_only = {
        ParkReason.TOKEN_INVALID,
        ParkReason.BUDGET_EXCEEDED,
        ParkReason.UNCONFIRMED_SUBMIT,
        ParkReason.ADAPTER_FAILED,
        ParkReason.SELECTOR_BROKEN,
        ParkReason.UNVERIFIED_CONTACT,
        ParkReason.CONTACT_NOT_FOUND,
    }
    assert not engine_only & MODEL_PARK_REASONS
    assert model_park_reason(ParkReason.TOKEN_INVALID) is ParkReason.LOW_CONFIDENCE
    assert model_park_reason(ParkReason.CAPTCHA) is ParkReason.CAPTCHA


async def test_other_members_token_cannot_reach_a_run() -> None:
    tokens = JobTokenService()
    runs = ActiveRuns()
    registry = HandlerRegistry()
    register_spine_tools(registry, runs)
    asha = tokens.issue("asha", "opp-1", [ToolName.GET_JOB]).claims
    runs.open(asha, job=_job())
    ravi = tokens.issue("ravi", "opp-1", [ToolName.GET_JOB]).claims
    with pytest.raises(ToolAuthError):
        await registry.call(ToolContext(claims=ravi), ToolName.GET_JOB, {})
    # Forged claims with the same token id but another member are refused too.
    forged = asha.model_copy(update={"member_id": "ravi"})
    with pytest.raises(ToolAuthError):
        runs.get(ToolContext(claims=forged))


class _ChoiceSession(FakeSession):
    """A session that kept the options of one dropdown from its last observe."""

    def field_choices(self, ref: str) -> tuple[str, list[str]] | None:
        return ("Country/Region Code:", ["India (+91)"]) if ref == "e16" else None


def test_field_choices_come_only_from_the_callers_own_session() -> None:
    tokens = JobTokenService()
    runs = ActiveRuns()
    asha = tokens.issue("asha", "opp-1", [ToolName.LOOKUP_ANSWER]).claims
    runs.open(asha, session=_ChoiceSession("asha", "opp-1"))
    assert runs.field_choices(ToolContext(claims=asha), "e16") == (
        "Country/Region Code:",
        ["India (+91)"],
    )
    assert runs.field_choices(ToolContext(claims=asha), "e99") is None
    # Another member's token, a session that keeps no snapshot, no session: nothing.
    ravi = tokens.issue("ravi", "opp-1", [ToolName.LOOKUP_ANSWER]).claims
    assert runs.field_choices(ToolContext(claims=ravi), "e16") is None
    plain = tokens.issue("asha", "opp-2", [ToolName.LOOKUP_ANSWER]).claims
    runs.open(plain, session=FakeSession("asha", "opp-2"))
    assert runs.field_choices(ToolContext(claims=plain), "e16") is None
    bare = tokens.issue("asha", "opp-3", [ToolName.LOOKUP_ANSWER]).claims
    runs.open(bare)
    assert runs.field_choices(ToolContext(claims=bare), "e16") is None


def test_field_choices_reach_through_the_runs_recording_wrapper() -> None:
    """A model run registers the spine's RecordingSession, never the gated session
    itself (seen live: the options never reached lookup_answer and a phone-code
    dropdown the member's country answers parked the job)."""
    tokens = JobTokenService()
    runs = ActiveRuns()
    asha = tokens.issue("asha", "opp-1", [ToolName.LOOKUP_ANSWER]).claims
    runs.open(asha, session=RecordingSession(_ChoiceSession("asha", "opp-1")))
    assert runs.field_choices(ToolContext(claims=asha), "e16") == (
        "Country/Region Code:",
        ["India (+91)"],
    )
    plain = tokens.issue("asha", "opp-2", [ToolName.LOOKUP_ANSWER]).claims
    runs.open(plain, session=RecordingSession(FakeSession("asha", "opp-2")))
    assert runs.field_choices(ToolContext(claims=plain), "e16") is None


async def test_tool_calls_past_the_turn_budget_are_refused_by_the_engine() -> None:
    """T7, seen live: a step the model CLI was told to stop at 38 turns made 68 tool
    calls. The engine serves no more calls than the application has turns left; the
    first refusal parks the job on its budget, which the member may renew."""
    tokens = JobTokenService()
    runs = ActiveRuns()
    audit = InMemoryAuditSink()
    registry = HandlerRegistry(audit=audit, count_call=runs.count_call)
    register_spine_tools(registry, runs)
    claims = tokens.issue("asha", "opp-1", [ToolName.GET_JOB]).claims
    run = runs.open(claims, job=_job(), max_calls=2)
    ctx = ToolContext(claims=claims)
    await registry.call(ctx, ToolName.GET_JOB, {})
    await registry.call(ctx, ToolName.GET_JOB, {})
    for _ in range(2):
        with pytest.raises(BudgetExceeded):
            await registry.call(ctx, ToolName.GET_JOB, {})
    assert [p.reason for p in run.record.engine_parks] == [ParkReason.BUDGET_EXCEEDED]
    assert audit.events[-1].outcome == "refused:budget_exceeded"
    # A run without a cap (a step outside an application's budget) is not counted.
    free = tokens.issue("asha", "opp-2", [ToolName.GET_JOB]).claims
    runs.open(free, job=_job("opp-2"))
    for _ in range(5):
        await registry.call(ToolContext(claims=free), ToolName.GET_JOB, {})


def test_run_must_match_its_token() -> None:
    tokens = JobTokenService()
    runs = ActiveRuns()
    claims = tokens.issue("asha", "opp-1", [ToolName.GET_JOB]).claims
    with pytest.raises(ValueError, match="opportunity"):
        runs.open(claims, job=_job("opp-2"))
    runs.open(claims, job=_job())
    with pytest.raises(ValueError, match="already open"):
        runs.open(claims)
    assert runs.close(claims.token_id) is not None
    assert len(runs) == 0
    with pytest.raises(ToolAuthError):
        runs.session(ToolContext(claims=claims))


def test_every_tool_has_a_spec() -> None:
    assert set(TOOL_SPECS) == set(ToolName)
    assert TOOL_SPECS[ToolName.GET_JOB].input_model is EmptyInput
