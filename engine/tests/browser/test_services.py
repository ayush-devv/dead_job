"""Services around the session: BF1 posting check, evidence retention, LinkedIn meter,
learning loop, lifecycle events, accounts, tool handlers, runner mapping, CDP rules, CLI
(BF1, BF3, PV6, S1, S7, X6, E2, B3, TM9, R1)."""

from __future__ import annotations

import gzip
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import httpx
import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from snoozehire.adapters.base import BaseFormAdapter, outcome_from_submit
from snoozehire.adapters.runner import run_apply
from snoozehire.browser.evidence import (
    MASK,
    EvidenceStore,
    TraceEntry,
    mask_secrets,
    prune_evidence,
)
from snoozehire.browser.learning import ProposalWriter, proposal_steps
from snoozehire.browser.linkedin import LinkedInBudgetExhausted, LinkedInMeter
from snoozehire.browser.posting import PostingStatus, check_posting_open
from snoozehire.browser.runtime import default_profile_dir, validate_cdp_url
from snoozehire.browser.services import ProvenanceAtsGate, StoreApplyEvents, VaultAccountService
from snoozehire.browser.tools import (
    ActHandler,
    SessionProvider,
    SubmitApplicationHandler,
    register_browser_tools,
)
from snoozehire.contracts.adapters import (
    ApplyAdapter,
    ApplyContext,
    ApplyOutcome,
    ApplySession,
    ApplyStatus,
    FillReport,
)
from snoozehire.contracts.connectors import PortalAccount
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    Blocked,
    KillSwitchEngaged,
    ToolAuthError,
)
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.policy import (
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PauseReason,
    PolicyRefusal,
    SideEffectOutcome,
)
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    JobTokenClaims,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
    ToolContext,
    ToolName,
    ToolRegistry,
)
from tests.browser.helpers import MEMBER, FakeSecrets, fixed_clock, make_job
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy, StaticAnswerProvider

# --------------------------------------------------------------------------- BF1


def _client(status: int, body: str, url: str = "https://jobs.lever.co/acme/1") -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body, request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=url)


@pytest.mark.parametrize(
    ("status", "body", "portal", "expected"),
    [
        (
            200,
            "<h1>Backend Engineer</h1><a>Apply for this job</a>",
            PortalKind.LEVER,
            PostingStatus.OPEN,
        ),
        (404, "", PortalKind.LEVER, PostingStatus.CLOSED),
        (410, "", PortalKind.UNKNOWN, PostingStatus.CLOSED),
        (
            200,
            "<p>The job you are looking for is no longer open.</p>",
            PortalKind.GREENHOUSE,
            PostingStatus.CLOSED,
        ),
        (200, "<p>No longer accepting applications</p>", PortalKind.LINKEDIN, PostingStatus.CLOSED),
        (403, "<h1>Access denied</h1>", PortalKind.WORKDAY, PostingStatus.BLOCKED),
        (200, "<title>Just a moment...</title>", PortalKind.UNKNOWN, PostingStatus.BLOCKED),
        (503, "maintenance", PortalKind.UNKNOWN, PostingStatus.UNKNOWN),
    ],
)
async def test_posting_open_check(
    status: int, body: str, portal: PortalKind, expected: PostingStatus
) -> None:
    async with _client(status, body) as client:
        result = await check_posting_open(
            "https://jobs.lever.co/acme/1", portal=portal, client=client
        )
    assert result.status is expected, result


async def test_posting_check_is_offline_unless_live() -> None:
    result = await check_posting_open("https://jobs.lever.co/acme/1")
    assert result.status is PostingStatus.UNKNOWN
    assert "live" in result.reason


async def test_posting_check_on_local_server(site: object) -> None:
    from tests.browser.helpers import FixtureServer

    assert isinstance(site, FixtureServer)
    ok = await check_posting_open(site.url("portals/lever/posting.html"), portal=PortalKind.LEVER)
    assert ok.status is PostingStatus.OPEN
    missing = await check_posting_open(site.url("portals/lever/nope.html"), portal=PortalKind.LEVER)
    assert missing.status is PostingStatus.CLOSED


# --------------------------------------------------------------------------- evidence


def test_mask_secrets() -> None:
    html = '<input type="password" value="hunter22"><input value="x" type="password"><p>code 246810</p>'
    masked = mask_secrets(html, ["246810"])
    assert "hunter22" not in masked
    assert "246810" not in masked
    assert MASK in masked


def test_evidence_store_and_retention(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path, "asha", "opp:1", clock=fixed_clock)
    page = store.write_page("<p>secret-value</p>", "page", ["secret-value"])
    assert page.path.endswith(".html.gz")
    assert ":" not in Path(page.path).name
    assert b"secret-value" not in gzip.decompress(Path(page.path).read_bytes())
    trace = store.write_trace(
        [TraceEntry(at="t", action="type", value_hint="<typed 4 chars>")], "trace"
    )
    shot = store.write_screenshot(b"\x89PNG fake", "shot")
    old = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    os.utime(trace.path, (old, old))
    removed = prune_evidence(
        tmp_path, trace_retention_days=30, now=datetime(2026, 11, 29, tzinfo=UTC)
    )
    assert [str(p) for p in removed] == [trace.path]
    assert Path(shot.path).exists()
    assert Path(page.path).exists()
    assert len({page.sha256, shot.sha256}) == 2


def test_evidence_of_unfinished_runs_expires_with_the_traces(tmp_path: Path) -> None:
    """The screenshot and page of a run that ended without a submit (a partly filled
    form) are diagnostics: they go with the traces. Proof of an application stays."""
    store = EvidenceStore(tmp_path, "asha", "opp-1", clock=fixed_clock)
    stopped_shot = store.write_screenshot(b"\x89PNG fake", "end-of-run-standard")
    stopped_page = store.write_page("<p>form</p>", "parked-workday", [])
    proof = store.write_screenshot(b"\x89PNG other", "confirmation")
    old = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    for ref in (stopped_shot, stopped_page, proof):
        os.utime(ref.path, (old, old))
    removed = prune_evidence(
        tmp_path, trace_retention_days=30, now=datetime(2026, 11, 29, tzinfo=UTC)
    )
    assert sorted(str(p) for p in removed) == sorted([stopped_shot.path, stopped_page.path])
    assert Path(proof.path).exists()


# --------------------------------------------------------------------------- LinkedIn (S1, S7)


async def test_linkedin_meter_charges_paces_and_caps() -> None:
    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 2})
    now = [100.0]
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    meter = LinkedInMeter(
        policy, MEMBER, min_interval_seconds=3.0, clock=lambda: now[0], sleep=sleep
    )
    await meter.spend(ModuleName.DISCOVERY, what="search page")
    now[0] += 1.0
    await meter.spend(ModuleName.INBOX, what="inbox")
    assert waits == [pytest.approx(2.0)]
    with pytest.raises(LinkedInBudgetExhausted):
        await meter.spend(ModuleName.APPLY)
    assert meter.actions == 2
    await policy.kill_switch.engage(member_id=None, reason="x", actor="admin:x")
    policy.limits.clear()
    with pytest.raises(KillSwitchEngaged):
        await meter.spend(ModuleName.APPLY)


async def test_linkedin_warning_pauses_all_modules() -> None:
    policy = InMemoryPolicy()
    meter = LinkedInMeter(policy, MEMBER, min_interval_seconds=0)
    with pytest.raises(AccountHealthWarning):
        await meter.report_warning("unusual activity")
    assert await policy.paused_reason(MEMBER, ModuleName.COLLECTOR) is PauseReason.LINKEDIN_WARNING


# --------------------------------------------------------------------------- X6


def test_learning_loop_writes_a_proposal_only(tmp_path: Path) -> None:
    trace = [
        TraceEntry(at="t", action="goto", target="https://careers.acme.test/apply"),
        TraceEntry(at="t", action="observe"),
        TraceEntry(
            at="t",
            action="type",
            selector="css=#first_name",
            label="First name",
            value_hint="<typed 4 chars>",
        ),
        TraceEntry(
            at="t", action="upload", selector="css=#resume", label="Resume", value_hint="resume"
        ),
        TraceEntry(at="t", action="click", selector="css=#next", label="Next", outcome="refused"),
        TraceEntry(at="t", action="submit_application", selector="css=#submit", label="Submit"),
    ]
    steps = proposal_steps(trace)
    assert [s["kind"] for s in steps] == ["goto", "fill", "upload", "submit"]
    writer = ProposalWriter(tmp_path / "proposals", clock=fixed_clock)
    proposal = writer.propose(member_id=MEMBER, portal_host="careers.acme.test", trace=trace)
    assert proposal is not None
    assert proposal.status.value == "proposed"
    assert (
        "+++ b/engine/src/snoozehire/adapters/proposed/proposed_careers_acme_test.py"
        in proposal.diff
    )
    assert "css=#first_name" in proposal.diff
    assert "Asha" not in proposal.diff
    assert (tmp_path / "proposals" / f"{proposal.id}.diff").exists()
    assert writer.propose(member_id=MEMBER, portal_host="x", trace=trace[:3]) is None
    source = "".join(
        line[1:]
        for line in proposal.diff.splitlines(keepends=True)
        if line.startswith("+") and not line.startswith("+++")
    )
    namespace: dict[str, object] = {}
    exec(compile(source, "proposed.py", "exec"), namespace)  # noqa: S102 - our own generated code
    adapter_cls = cast("type[BaseFormAdapter]", namespace["ProposedCareersAcmeTestAdapter"])
    adapter = adapter_cls()
    assert adapter.detect("https://careers.acme.test/apply") == 0.9


# --------------------------------------------------------------------------- lifecycle, accounts


async def test_store_events_and_provenance_gate(tmp_path: Path) -> None:
    from snoozehire.contracts.jobs import JobPosting, SourceKind, SourceRef

    store = InMemoryOpportunityStore()
    posting = JobPosting(
        title="Backend Engineer II",
        company="Acme Careers Testbed",
        source_refs=[SourceRef(source=SourceKind.TESTBED, source_job_id="tb-1")],
    )
    opp = (await store.upsert_posting(MEMBER, posting)).opportunity
    for state in (LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED):
        await store.transition(MEMBER, opp.id, state, reason="test", actor="engine")
    job = make_job("http://127.0.0.1/jobs/1", tmp_path, opportunity_id=opp.id)
    events = StoreApplyEvents(store)
    gate = ProvenanceAtsGate(store)
    assert not await gate.ready(job)
    saved = await store.get(MEMBER, opp.id)
    assert saved is not None
    store._opps[(MEMBER, opp.id)] = saved.model_copy(  # pyright: ignore[reportPrivateUsage]
        update={"resume_sha256": job.resume.sha256, "ats_score": 91.0}
    )
    assert await gate.ready(job)
    assert not await events.already_submitted(job)
    await events.submitted(job, unplanned=True, confirmation="text='Application sent'")
    after = await store.get(MEMBER, opp.id)
    assert after is not None
    assert after.state is LifecycleState.SUBMITTED_UNPLANNED
    assert await events.already_submitted(job)
    await events.submitted(job, unplanned=False, confirmation="again")  # not allowed: skipped
    history = await store.history(MEMBER, opp.id)
    assert history[-1].to_state is LifecycleState.SUBMITTED_UNPLANNED


async def test_vault_account_creation_follows_the_switch_and_is_keyed() -> None:
    secrets = FakeSecrets()
    policy = InMemoryPolicy()
    assert policy.autonomy.account_creation  # B3: on by default (30 November 2026)
    service = VaultAccountService(secrets, policy, email="asha.test@example.com", auto_create=True)
    policy.autonomy = policy.autonomy.model_copy(update={"account_creation": False})
    assert await service.account_for(MEMBER, "acme.wd5.myworkdayjobs.com") is None  # switched off
    policy.autonomy = policy.autonomy.model_copy(update={"account_creation": True})
    account = await service.account_for(MEMBER, "acme.wd5.myworkdayjobs.com")
    assert account is not None
    assert account.created_by_engine
    assert (await secrets.get(account.password_ref)).get_secret_value()
    again = await service.account_for(MEMBER, "acme.wd5.myworkdayjobs.com")
    assert again == account
    assert await service.create(MEMBER, "acme.wd5.myworkdayjobs.com") is None  # duplicate key
    assert isinstance(await secrets.get(account.password_ref), SecretStr)


async def test_a_created_account_is_persisted_before_the_creation_counts() -> None:
    """B3/BF4: ``persist`` runs before the key is marked done. When it fails, the key
    is released and the generated password removed, so the account is not lost with
    the key consumed; when it works, the stored account is the one returned."""
    secrets = FakeSecrets()
    policy = InMemoryPolicy()
    policy.autonomy = policy.autonomy.model_copy(update={"account_creation": True})
    host = "acme.wd5.myworkdayjobs.com"
    key = IdempotencyKey.for_account(MEMBER, host).value

    async def broken(account: PortalAccount) -> None:
        del account
        raise RuntimeError("database is down")

    failing = VaultAccountService(secrets, policy, email="asha.test@example.com", persist=broken)
    with pytest.raises(RuntimeError):
        await failing.create(MEMBER, host)
    assert key not in policy.keys  # released: a later attempt may create it
    assert secrets.values == {}

    saved: list[PortalAccount] = []

    async def store(account: PortalAccount) -> None:
        assert key in policy.keys  # reserved ...
        assert policy.keys[key] is None  # ... but not done yet
        saved.append(account)

    service = VaultAccountService(secrets, policy, email="asha.test@example.com", persist=store)
    account = await service.create(MEMBER, host)
    assert account is not None
    assert saved == [account]
    assert policy.keys[key] is SideEffectOutcome.DONE


# --------------------------------------------------------------------------- tools, runner


class _FakeSession:
    member_id = MEMBER
    opportunity_id = "opp-1"

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def act(self, request: ActInput) -> object:
        self.calls.append(request.target)
        raise Blocked(ParkReason.CAPTCHA, "challenge")

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        self.calls.append(request.target)
        return SubmitApplicationOutput(status=SubmitStatus.REFUSED, refusal="kill_switch")


class _Provider:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session
        self.parks: list[ParkInfo] = []

    async def session_for(self, claims: JobTokenClaims) -> object:
        del claims
        return self.session

    async def park(self, claims: JobTokenClaims, info: ParkInfo) -> None:
        del claims
        self.parks.append(info)


def _ctx(opportunity: str | None = "opp-1") -> ToolContext:
    now = datetime.now(UTC)
    claims = JobTokenClaims(
        token_id="tok-1",
        member_id=MEMBER,
        opportunity_id=opportunity,
        tools=frozenset({ToolName.ACT, ToolName.SUBMIT_APPLICATION}),
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
    )
    return ToolContext(claims=claims)


async def test_tool_handlers_require_refs_and_park() -> None:
    session = _FakeSession()
    provider = _Provider(session)
    act = ActHandler(cast("SessionProvider", provider))
    out = await act(_ctx(), ActInput(target="css=#submit", action=ActAction.CLICK))
    assert not out.ok
    assert out.refused is not None
    assert session.calls == []
    out = await act(_ctx(), ActInput(target="e3", action=ActAction.CLICK))
    assert not out.ok
    assert "parked" in out.detail
    assert provider.parks[0].reason is ParkReason.CAPTCHA
    with pytest.raises(ToolAuthError):
        await act(_ctx(opportunity=None), ActInput(target="e3", action=ActAction.CLICK))
    submit = SubmitApplicationHandler(cast("SessionProvider", provider))
    result = await submit(_ctx(), SubmitApplicationInput(target="e9"))
    assert result.refusal == "kill_switch"


async def test_register_browser_tools() -> None:
    class Registry:
        def __init__(self) -> None:
            self.handlers: dict[ToolName, object] = {}

        def register(self, name: ToolName, handler: object) -> None:
            assert name not in self.handlers
            self.handlers[name] = handler

    registry = Registry()
    register_browser_tools(
        cast("ToolRegistry", registry), cast("SessionProvider", _Provider(_FakeSession()))
    )
    assert set(registry.handlers) == {
        ToolName.OBSERVE,
        ToolName.OBSERVE_SCREENSHOT,
        ToolName.ACT,
        ToolName.EXTRACT,
        ToolName.FILL_CREDENTIAL,
        ToolName.FILL_OTP,
        ToolName.SUBMIT_APPLICATION,
    }


def test_outcome_mapping() -> None:
    done = outcome_from_submit(
        SubmitApplicationOutput(
            status=SubmitStatus.SUBMITTED, detail="Thanks", confirmation_url="https://x/thanks"
        )
    )
    assert done.status is ApplyStatus.SUBMITTED
    assert (
        outcome_from_submit(SubmitApplicationOutput(status=SubmitStatus.DRY_RUN)).status
        is ApplyStatus.READY
    )
    dup = outcome_from_submit(
        SubmitApplicationOutput(status=SubmitStatus.REFUSED, refusal=PolicyRefusal.DUPLICATE.value)
    )
    assert dup.status is ApplyStatus.FAILED
    assert dup.failure is not None
    cap = outcome_from_submit(
        SubmitApplicationOutput(
            status=SubmitStatus.REFUSED, refusal=PolicyRefusal.CAP_REACHED.value
        )
    )
    assert cap.park is not None
    assert cap.park.reason is ParkReason.BUDGET_EXCEEDED
    kill = outcome_from_submit(
        SubmitApplicationOutput(
            status=SubmitStatus.REFUSED, refusal=PolicyRefusal.KILL_SWITCH.value
        )
    )
    assert kill.status is ApplyStatus.FAILED


async def test_runner_maps_walls_and_stops(tmp_path: Path) -> None:
    class Walled:
        name = "walled"
        portal = PortalKind.UNKNOWN
        contract_version = "1.0"

        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def detect(self, url: str, html: str | None = None) -> float:
            return 0.0

        async def fill(self, ctx: ApplyContext) -> FillReport:
            raise self.exc

        async def submit(self, ctx: ApplyContext) -> ApplyOutcome:
            raise AssertionError

        async def verify(self, ctx: ApplyContext) -> ApplyOutcome:
            raise AssertionError

    job = make_job("http://127.0.0.1/x", tmp_path)
    ctx = ApplyContext(
        job=job,
        session=cast("ApplySession", _FakeSession()),
        answers=StaticAnswerProvider({}),
        policy=InMemoryPolicy(),
    )
    captcha = await run_apply(cast("ApplyAdapter", Walled(Blocked(ParkReason.CAPTCHA, "x"))), ctx)
    assert captcha.status is ApplyStatus.PARKED
    assert captcha.park is not None
    assert captcha.park.reason is ParkReason.CAPTCHA
    stopped = await run_apply(cast("ApplyAdapter", Walled(KillSwitchEngaged())), ctx)
    assert stopped.status is ApplyStatus.FAILED
    warned = await run_apply(
        cast("ApplyAdapter", Walled(AccountHealthWarning("linkedin", "restricted"))), ctx
    )
    assert warned.park is not None
    assert warned.park.reason is ParkReason.ACCOUNT_WARNING


# --------------------------------------------------------------------------- runtime, CLI


def test_cdp_url_must_be_internal(tmp_path: Path) -> None:
    for ok in (
        "http://127.0.0.1:9222",
        "ws://worker-asha:9222/devtools",
        "http://10.0.0.5:9222",
        "http://worker.internal:9222",
    ):
        assert validate_cdp_url(ok) == ok
    for bad in ("http://93.184.216.34:9222", "https://cdp.example.com", "ftp://127.0.0.1"):
        with pytest.raises(ValueError, match="CDP"):
            validate_cdp_url(bad)
    assert default_profile_dir(tmp_path, "asha:1").name == "profile"
    assert ":" not in str(default_profile_dir(tmp_path, "asha:1").relative_to(tmp_path))


def test_cli_prune_and_check(tmp_path: Path) -> None:
    from snoozehire.browser.cli import app

    runner = CliRunner()
    result = runner.invoke(app, ["prune-evidence", str(tmp_path), "--days", "30"])
    assert result.exit_code == 0
    assert "removed 0" in result.output
    result = runner.invoke(
        app, ["check-posting", "https://jobs.lever.co/acme/1", "--portal", "lever"]
    )
    assert result.exit_code == 1
    assert "unknown" in result.output


async def test_a_removed_engine_account_can_be_made_again(tmp_path: Path) -> None:
    """Seen live: an account record the member removed (its site never confirmed it)
    left its creation key used up, so the engine could never make it again."""
    secrets = FakeSecrets()
    policy = InMemoryPolicy()
    host = "careers.globex.example"
    first = await VaultAccountService(secrets, policy, email="asha.test@example.com").create(
        MEMBER, host
    )
    assert first is not None
    # The member removed it; a lookup that finds nothing stored may create again ...
    fresh = VaultAccountService(secrets, policy, email="asha.test@example.com")
    assert await fresh.create(MEMBER, host) is None  # a plain create is still a duplicate
    again = await fresh.create(MEMBER, host, recreate=True)
    assert again is not None
    assert IdempotencyKey.for_account(MEMBER, f"{host}#2").value in policy.keys
