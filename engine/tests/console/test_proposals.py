"""Learned proposals in the console (X6: never applied silently, S3: code never patched).

A playbook the member accepts is installed in their own playbooks folder and loaded by
the next tier-2 run on that site; an accepted adapter is only marked accepted.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from snoozehire.browser.evidence import TraceEntry
from snoozehire.browser.learning import ProposalWriter
from snoozehire.browser.proposal_book import ProposalBook
from snoozehire.config.paths import member_dir, playbooks_dir
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.adapters import AdapterProposal, ProposalStatus
from snoozehire.driver.claude_code import ClaudeCodeDriver, ClaudeCodeSettings
from tests.console.conftest import Env, csrf_of, laptop_client

HOST = "careers.acme.test"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _trace(*, submit: bool) -> list[TraceEntry]:
    steps = [
        TraceEntry(at="t0", action="goto", target=f"https://{HOST}/jobs/1", outcome="ok"),
        TraceEntry(at="t1", action="type", selector="#email", label="Email", outcome="ok"),
        TraceEntry(at="t2", action="click", selector="#next", label="Next", outcome="ok"),
    ]
    if submit:
        steps.append(
            TraceEntry(at="t3", action="submit_application", selector="#send", outcome="ok")
        )
    return steps


def _proposals(tmp_path: Path, member: str = "asha") -> tuple[AdapterProposal, AdapterProposal]:
    writer = ProposalWriter(member_dir(tmp_path, member) / "proposals", clock=lambda: NOW)
    playbook = writer.propose_playbook(
        member_id=member, portal_host=HOST, trace=_trace(submit=False), reason="stuck: Next"
    )
    adapter = writer.propose(member_id=member, portal_host=HOST, trace=_trace(submit=True))
    assert playbook is not None
    assert adapter is not None
    return playbook, adapter


def _client(env: Env, settings: ConsoleSettings, tmp_path: Path) -> TestClient:
    deps = dataclasses.replace(env.deps, proposals=ProposalBook(tmp_path))
    return laptop_client(create_app(deps, settings))


def test_the_page_lists_proposals_and_is_in_the_nav(
    env: Env, laptop_settings: ConsoleSettings, tmp_path: Path
) -> None:
    playbook, adapter = _proposals(tmp_path)
    client = _client(env, laptop_settings, tmp_path)
    page = client.get("/proposals")
    assert page.status_code == 200
    text = page.text
    assert 'href="/proposals"' in text
    assert HOST in text
    assert playbook.id in text
    assert adapter.id in text
    assert "playbook" in text
    assert "adapter" in text
    assert "2026-12-01 09:00" in text
    assert "# careers.acme.test (proposed)" in text  # the playbook preview
    assert "+class ProposedCareersAcmeTestAdapter" in text  # the adapter diff


def test_accepting_a_playbook_installs_it_for_the_member(
    env: Env, laptop_settings: ConsoleSettings, tmp_path: Path
) -> None:
    playbook, _ = _proposals(tmp_path)
    book = ProposalBook(tmp_path)
    assert book.installed_playbook("asha", HOST) is None
    client = _client(env, laptop_settings, tmp_path)
    token = csrf_of(client, "/proposals")
    response = client.post(
        f"/proposals/{playbook.id}/decide", data={"action": "accept", "csrf_token": token}
    )
    assert response.status_code == 303
    skill = playbooks_dir(tmp_path, "asha") / playbook.adapter / "SKILL.md"
    assert skill.is_file()
    text = skill.read_text(encoding="utf-8")
    assert text.startswith("---\nname: playbook-proposed-careers-acme-test\n")
    assert "+++" not in text
    assert book.installed_playbook("asha", HOST) == playbook.adapter
    assert book.installed_playbook("bo", HOST) is None  # per member (TM2)
    decided = book.get("asha", playbook.id)
    assert decided is not None
    assert decided.status is ProposalStatus.ACCEPTED
    assert "console.proposal.accept" in env.actions()

    # Rejecting it later removes the installed playbook again.
    token = csrf_of(client, "/proposals")
    client.post(f"/proposals/{playbook.id}/decide", data={"action": "reject", "csrf_token": token})
    assert not skill.exists()
    assert book.installed_playbook("asha", HOST) is None


def test_accepting_an_adapter_only_marks_it(
    env: Env, laptop_settings: ConsoleSettings, tmp_path: Path
) -> None:
    _, adapter = _proposals(tmp_path)
    client = _client(env, laptop_settings, tmp_path)
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
    token = csrf_of(client, "/proposals")
    response = client.post(
        f"/proposals/{adapter.id}/decide", data={"action": "accept", "csrf_token": token}
    )
    assert response.status_code == 303
    after = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
    assert after == before  # no code, no playbook written: only the status changed
    decided = ProposalBook(tmp_path).get("asha", adapter.id)
    assert decided is not None
    assert decided.status is ProposalStatus.ACCEPTED
    assert "Nothing was changed in the code" in client.get("/proposals").text


def test_decisions_need_csrf_and_the_members_own_proposal(
    env: Env, laptop_settings: ConsoleSettings, tmp_path: Path
) -> None:
    playbook, _ = _proposals(tmp_path, member="bo")
    client = _client(env, laptop_settings, tmp_path)
    no_token = client.post(f"/proposals/{playbook.id}/decide", data={"action": "accept"})
    assert no_token.status_code == 403
    token = csrf_of(client, "/proposals")
    other = client.post(
        f"/proposals/{playbook.id}/decide", data={"action": "accept", "csrf_token": token}
    )
    assert other.status_code == 404  # Bo's proposal is not Asha's
    bad = client.post(
        "/proposals/..%2F..%2Fx/decide", data={"action": "accept", "csrf_token": token}
    )
    assert bad.status_code == 404
    assert ProposalBook(tmp_path).installed_playbook("bo", HOST) is None


def test_the_driver_finds_an_accepted_playbook(tmp_path: Path) -> None:
    playbook, _ = _proposals(tmp_path)
    ProposalBook(tmp_path).decide("asha", playbook.id, accept=True)
    settings = ClaudeCodeSettings(runs_root=tmp_path / "runs", data_dir=tmp_path)
    driver = ClaudeCodeDriver(settings, secrets=None)  # pyright: ignore[reportArgumentType]
    config = tmp_path / "config"
    problem = driver._install_skills([playbook.adapter], config, "asha")  # pyright: ignore[reportPrivateUsage]
    assert problem is None
    assert (config / "skills" / playbook.adapter / "SKILL.md").is_file()
    missing = driver._install_skills([playbook.adapter], tmp_path / "other", "bo")  # pyright: ignore[reportPrivateUsage]
    assert missing is not None


def test_rejecting_an_older_proposal_keeps_a_newer_accepted_one(tmp_path: Path) -> None:
    """Several proposals share a host (one skill name): rejecting one never removes the
    playbook another accepted proposal installed."""
    first, _ = _proposals(tmp_path)
    writer = ProposalWriter(member_dir(tmp_path, "asha") / "proposals", clock=lambda: NOW)
    second = writer.propose_playbook(
        member_id="asha", portal_host=HOST, trace=_trace(submit=False), reason="needs_answer: X"
    )
    assert second is not None
    book = ProposalBook(tmp_path)
    book.decide("asha", first.id, accept=True)
    book.decide("asha", second.id, accept=True)
    book.decide("asha", first.id, accept=False)
    assert book.installed_playbook("asha", HOST) == second.adapter
    text = (playbooks_dir(tmp_path, "asha") / second.adapter / "SKILL.md").read_text("utf-8")
    assert "needs_answer: X" in text
    assert f"description: Accepted playbook for {HOST}" in text
