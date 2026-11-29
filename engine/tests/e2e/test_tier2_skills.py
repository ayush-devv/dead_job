"""Tier 2 with the real Claude Code driver (ADR-0001, ADR-0011): the composition root
picks a playbook that exists in the skills folder the driver copies from, so a tier-2
run starts on a laptop with no ``SNOOZEHIRE_SKILLS_DIR`` and for a portal without its
own playbook (ICIMS falls back to ``playbook-unknown``).

The ``claude`` subprocess is a recording fake; the browser is a fake session. Nothing
leaves loopback and no model is called.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.app import EngineSettings, build_engine
from snoozehire.app.engine import playbook_for
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.adapters import ApplyJob, ApplyStatus
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.jobs import JobPosting, PortalKind
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact
from snoozehire.driver.claude_code import ClaudeCodeDriver
from snoozehire.server.skills import UNKNOWN_PLAYBOOK
from snoozehire.spine.apply import allowed_hosts
from tests.e2e.conftest import MEMBER, asha_config
from tests.spine.browser_fakes import FakeSessions
from tests.spine.fakes import MemorySecretStore, RecordingRunner, cli_json

pytestmark = pytest.mark.e2e


def _job(posting: JobPosting, portal: PortalKind) -> ApplyJob:
    url = posting.apply_route.url or ""
    return ApplyJob(
        member_id=MEMBER,
        opportunity_id=f"opp-{portal.value}",
        posting=posting,
        apply_url=url,
        portal=portal,
        allowed_hosts=allowed_hosts(url, portal),
        idempotency_key=IdempotencyKey.for_submit(MEMBER, f"opp-{portal.value}"),
        resume=ResumeArtifact(
            path="/data/asha/resumes/opp/resume.pdf",
            sha256="a" * 64,
            format=OutputFormat.PDF,
            page_count=1,
        ),
    )


def test_laptop_settings_find_the_bundled_skills_without_the_env_var(tmp_path: Path) -> None:
    settings = EngineSettings.from_env(tmp_path, mode=RunMode.LAPTOP, environ={})
    assert settings.skills_root is not None
    assert (settings.skills_root / UNKNOWN_PLAYBOOK / "SKILL.md").is_file()
    # A portal without its own playbook gets the generic one, never a missing name.
    assert playbook_for(PortalKind.ICIMS, settings.skills_root) == UNKNOWN_PLAYBOOK
    assert playbook_for(PortalKind.GREENHOUSE, settings.skills_root) == "playbook-greenhouse"
    # Directly built settings resolve the same folder.
    assert EngineSettings(data_dir=tmp_path).resolved_skills_root() == settings.skills_root


@pytest.mark.parametrize(
    ("portal", "expected"),
    [(PortalKind.ICIMS, UNKNOWN_PLAYBOOK), (PortalKind.TESTBED, "playbook-testbed")],
)
async def test_tier2_apply_runs_the_real_driver_with_an_existing_playbook(
    tmp_path: Path,
    sample_posting: JobPosting,
    monkeypatch: pytest.MonkeyPatch,
    portal: PortalKind,
    expected: str,
) -> None:
    runner = RecordingRunner(cli_json(result="no submit button found", turns=3))
    engine = build_engine(
        EngineSettings.from_env(tmp_path / "data", mode=RunMode.LAPTOP, environ={}),
        configs=StaticConfigProvider([asha_config()]),
        secrets=MemorySecretStore({(MEMBER, "claude/token"): "sk-test-token"}),
        mail=lambda member_id: None,
        adapters=[],  # no tier-1 adapter: every job goes to the tier-2 model run
        process_runner=runner,
    )
    assert isinstance(engine.driver, ClaudeCodeDriver)
    sessions = FakeSessions()
    monkeypatch.setattr(engine.sessions, "open", sessions.open)
    await engine.start()
    try:
        outcome = await engine.executor.apply(_job(sample_posting, portal), driver=engine.driver)
    finally:
        await engine.close()

    # The model run started (no "unknown skill" / "no skills_root" error) with exactly
    # the playbook the composition root chose, copied in from the skills folder.
    [run] = runner.runs
    assert run.skills == [expected]
    assert len(sessions.opened) == 1
    assert outcome.status is not ApplyStatus.FAILED, outcome.reason
    assert outcome.status is ApplyStatus.PARKED  # ended without submitting: member decides
