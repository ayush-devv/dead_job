"""X6/B2: a tier-2 run on a portal no tier-1 adapter claims proposes an adapter (after a
submit) or a playbook (after a park). The proposal is written to the member's proposals
directory only; no adapter, skill or other repository file changes (S3)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from snoozehire.browser.evidence import TraceEntry
from snoozehire.browser.learning import ProposalWriter, TracedSession
from snoozehire.contracts.adapters import ApplyJob, ApplyStatus
from snoozehire.contracts.jobs import JobPosting, PortalKind
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact
from snoozehire.contracts.tools import ToolName
from snoozehire.mcp import ActiveRuns, HandlerRegistry, JobTokenService, register_spine_tools
from snoozehire.mcp.access import EngineToolAccess
from snoozehire.spine.apply import AdapterApplyExecutor, AgentApplyExecutor
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import (
    FakeAdapter,
    FakeSession,
    FakeSessions,
    ToolCall,
    ToolCallingDriver,
    register_browser_tools,
)

REPO = Path(__file__).resolve().parents[3]
WATCHED = (REPO / "engine/src/snoozehire/adapters", REPO / "skills")

TRACE = [
    TraceEntry(at="t", action="goto", target="https://careers.acme.test/jobs/1/apply"),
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
    TraceEntry(at="t", action="submit_application", selector="css=#submit", label="Submit"),
]


class TracedFakeSession(FakeSession):
    """A fake session that keeps a masked step trace, like the gated session."""

    def __init__(self, member_id: str, opportunity_id: str, trace: list[TraceEntry]) -> None:
        super().__init__(member_id, opportunity_id)
        self.trace = trace


def _snapshot() -> dict[str, int]:
    files: dict[str, int] = {}
    for root in WATCHED:
        for path in root.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                files[str(path)] = path.stat().st_mtime_ns
    return files


@pytest.fixture
def unknown_job(sample_posting: JobPosting, tmp_path: Path) -> ApplyJob:
    url = "https://careers.acme.test/jobs/1/apply"
    return ApplyJob(
        member_id="asha",
        opportunity_id="opp-1",
        posting=sample_posting,
        apply_url=url,
        portal=PortalKind.UNKNOWN,
        allowed_hosts=["careers.acme.test"],
        idempotency_key=IdempotencyKey.for_submit("asha", "opp-1"),
        resume=ResumeArtifact(
            path=str(tmp_path / "resume.pdf"),
            sha256="a" * 64,
            format=OutputFormat.PDF,
            page_count=1,
        ),
    )


class World:
    """Tier 1 with no adapter for the URL, falling back to tier 2 with proposals on."""

    def __init__(
        self,
        proposals_root: Path,
        *,
        trace: list[TraceEntry] | None = None,
        adapters: list[FakeAdapter] | None = None,
        writer: Callable[[str], ProposalWriter] | None = None,
    ) -> None:
        self.root = proposals_root
        self.tokens = JobTokenService()
        self.runs = ActiveRuns()
        self.registry = HandlerRegistry()
        register_spine_tools(self.registry, self.runs)
        register_browser_tools(self.registry, self.runs)
        self.access = EngineToolAccess(self.tokens, self.runs, "http://127.0.0.1:1/mcp")
        steps = list(TRACE if trace is None else trace)
        self.sessions = FakeSessions(
            lambda j: TracedFakeSession(j.member_id, j.opportunity_id, list(steps))
        )
        agent = AgentApplyExecutor(
            self.access,
            self.sessions,
            proposals=writer or (lambda member: ProposalWriter(self.dir(member), clock=_clock)),
        )
        self.executor = AdapterApplyExecutor(
            adapters or [],
            self.sessions,
            lambda member: StaticAnswerProvider({}),
            InMemoryPolicy(),
            fallback=agent,
        )

    def dir(self, member: str) -> Path:
        return self.root / member / "proposals"

    def driver(self, *calls: ToolCall) -> ToolCallingDriver:
        return ToolCallingDriver(self.access, self.registry, self.tokens.verify, calls)

    def files(self, suffix: str) -> list[Path]:
        folder = self.dir("asha")
        return sorted(folder.glob(f"*{suffix}")) if folder.exists() else []


def _clock() -> datetime:
    return datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


SUBMIT = ToolCall(ToolName.SUBMIT_APPLICATION, {"target": "e42"})
GET_JOB = ToolCall(ToolName.GET_JOB)
PARK = ToolCall(ToolName.PARK_JOB, {"reason": "needs_answer", "detail": "notice period?"})


def test_traced_sessions_are_recognised() -> None:
    assert isinstance(TracedFakeSession("asha", "opp-1", []), TracedSession)
    assert not isinstance(FakeSession("asha", "opp-1"), TracedSession)


async def test_unknown_portal_submit_proposes_exactly_one_adapter(
    unknown_job: ApplyJob, tmp_path: Path
) -> None:
    before = _snapshot()
    world = World(tmp_path)
    outcome = await world.executor.apply(unknown_job, driver=world.driver(GET_JOB, SUBMIT))
    assert outcome.status is ApplyStatus.SUBMITTED
    diffs = world.files(".diff")
    assert len(diffs) == 1
    assert len(world.files(".json")) == 1
    diff = diffs[0].read_text()
    assert "+++ b/engine/src/snoozehire/adapters/proposed/proposed_careers_acme_test.py" in diff
    assert "css=#first_name" in diff
    assert "Asha" not in diff  # the trace never holds typed values
    assert _snapshot() == before  # nothing in the repository changed


async def test_unknown_portal_park_proposes_exactly_one_playbook(
    unknown_job: ApplyJob, tmp_path: Path
) -> None:
    before = _snapshot()
    parked_trace = TRACE[:4]
    world = World(tmp_path, trace=parked_trace)
    outcome = await world.executor.apply(unknown_job, driver=world.driver(GET_JOB, PARK))
    assert outcome.status is ApplyStatus.PARKED
    diffs = world.files(".diff")
    assert len(diffs) == 1
    diff = diffs[0].read_text()
    assert "+++ b/skills/playbook-proposed-careers-acme-test/SKILL.md" in diff
    assert "needs_answer" in diff
    assert "css=#resume" in diff
    assert _snapshot() == before


async def test_no_proposal_for_dry_runs_tier1_or_unknown_outcomes(
    unknown_job: ApplyJob, tmp_path: Path
) -> None:
    world = World(tmp_path)
    dry = unknown_job.model_copy(update={"dry_run": True})
    await world.executor.apply(dry, driver=world.driver(GET_JOB, SUBMIT))
    assert world.files(".diff") == []
    # A tier-1 adapter claims the URL: no model run, nothing to learn.
    claimed = World(tmp_path / "t1", adapters=[FakeAdapter()])
    known = unknown_job.model_copy(update={"apply_url": "http://127.0.0.1:8000/jobs/1/apply"})
    outcome = await claimed.executor.apply(known, driver=claimed.driver())
    assert outcome.status is ApplyStatus.SUBMITTED
    assert claimed.files(".diff") == []
    # A park with no steps observed (only a goto) proposes nothing.
    empty = World(tmp_path / "empty", trace=TRACE[:1])
    await empty.executor.apply(unknown_job, driver=empty.driver(GET_JOB, PARK))
    assert empty.files(".diff") == []


async def test_a_proposal_failure_never_changes_the_outcome(
    unknown_job: ApplyJob, tmp_path: Path
) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    world = World(tmp_path, writer=lambda member: ProposalWriter(blocker / member, clock=_clock))
    outcome = await world.executor.apply(unknown_job, driver=world.driver(GET_JOB, SUBMIT))
    assert outcome.status is ApplyStatus.SUBMITTED
