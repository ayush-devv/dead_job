"""Run controls go through the policy layer: pause, resume, kill switch, run now (H7, H8)."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.connectors import NotificationKind
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused
from snoozehire.contracts.policy import (
    IdempotencyKey,
    ModuleName,
    PauseReason,
    SideEffectKind,
    SideEffectRequest,
)
from snoozehire.store.runlog import describe_run
from tests.console.conftest import ASHA, BO, Env, csrf_of, laptop_client, server_client


def _submit_request(member_id: str = "asha") -> SideEffectRequest:
    return SideEffectRequest(
        kind=SideEffectKind.SUBMIT_APPLICATION,
        member_id=member_id,
        module=ModuleName.APPLY,
        idempotency_key=IdempotencyKey.for_submit(member_id, "opp-1"),
    )


def _post(client: TestClient, action: str, **data: str) -> None:
    token = csrf_of(client, "/controls")
    response = client.post(f"/controls/{action}", data={"csrf_token": token, **data})
    assert response.status_code == 303


def test_page_shows_modules_and_switch(laptop: TestClient) -> None:
    page = laptop.get("/controls").text
    for module in ModuleName:
        assert module.value in page
    assert "Stop everything" in page


def test_pause_one_module_through_policy(laptop: TestClient, env: Env) -> None:
    _post(laptop, "pause", module="apply", reason="lunch")
    assert asyncio.run(env.policy.paused_reason("asha", ModuleName.APPLY)) is PauseReason.MANUAL
    assert asyncio.run(env.policy.paused_reason("asha", ModuleName.OUTREACH)) is None
    decision = asyncio.run(env.policy.check(_submit_request()))
    assert not decision.allowed
    assert "paused: manual" in laptop.get("/controls").text
    alerts = asyncio.run(env.log.recent("asha"))
    assert alerts[0].notification.kind is NotificationKind.PAUSED


def test_pause_all_then_resume_all(laptop: TestClient, env: Env) -> None:
    _post(laptop, "pause", module="all")
    for module in ModuleName:
        assert asyncio.run(env.policy.paused_reason("asha", module)) is PauseReason.MANUAL
    _post(laptop, "resume", module="all")
    assert asyncio.run(env.policy.paused_reason("asha", ModuleName.APPLY)) is None
    assert asyncio.run(env.policy.check(_submit_request())).allowed


def test_kill_switch_stops_side_effects_and_notifies(laptop: TestClient, env: Env) -> None:
    _post(laptop, "kill", reason="something looks wrong")
    assert asyncio.run(env.policy.kill_switch.is_engaged("asha"))
    assert not asyncio.run(env.policy.kill_switch.is_engaged("bo"))
    with pytest.raises(KillSwitchEngaged):
        asyncio.run(env.policy.authorize(_submit_request()))
    assert "Engaged" in laptop.get("/controls").text
    kinds = [r.notification.kind for r in asyncio.run(env.log.recent("asha"))]
    assert NotificationKind.KILL_SWITCH in kinds
    event = next(e for e in env.audit.events if e.action == "console.kill_switch.engage")
    assert event.actor == "member:asha"
    assert event.reason == "something looks wrong"


def test_release_kill_switch(laptop: TestClient, env: Env) -> None:
    _post(laptop, "kill")
    _post(laptop, "release")
    assert not asyncio.run(env.policy.kill_switch.is_engaged("asha"))
    assert "Kill switch released." in laptop.get("/controls").text


def test_member_release_does_not_lift_global_switch(server_app: FastAPI, env: Env) -> None:
    asyncio.run(env.policy.kill_switch.engage(member_id=None, reason="global", actor="admin:admin"))
    client = server_client(server_app, ASHA.tailscale_login)
    _post(client, "release")
    assert asyncio.run(env.policy.kill_switch.is_engaged("asha"))
    assert "global kill switch is still on" in client.get("/controls").text


def test_run_now_calls_the_spine(laptop: TestClient, env: Env) -> None:
    _post(laptop, "run-now", module="discovery")
    _post(laptop, "run-now", module="all")
    assert env.runner.runs == [("asha", ModuleName.DISCOVERY), ("asha", None)]
    page = laptop.get("/controls").text
    assert "Started a run of all (run-2)." in page


def test_run_now_refused_under_kill_switch(laptop: TestClient, env: Env) -> None:
    _post(laptop, "kill")
    _post(laptop, "run-now", module="apply")
    assert env.runner.runs == []
    refused = [e for e in env.audit.events if e.action == "console.run_now"]
    assert refused[-1].outcome == "refused"
    assert refused[-1].reason == "kill_switch"


def test_run_now_refused_for_paused_module(laptop: TestClient, env: Env) -> None:
    _post(laptop, "pause", module="outreach")
    _post(laptop, "run-now", module="outreach")
    assert env.runner.runs == []
    assert "outreach is paused" in laptop.get("/controls").text


def test_unknown_action_and_module(laptop: TestClient) -> None:
    token = csrf_of(laptop, "/controls")
    assert laptop.post("/controls/explode", data={"csrf_token": token}).status_code == 404
    response = laptop.post("/controls/pause", data={"csrf_token": token, "module": "everything"})
    assert response.status_code == 400


def test_controls_are_member_scoped(server_app: FastAPI, env: Env) -> None:
    asha = server_client(server_app, ASHA.tailscale_login)
    _post(asha, "pause", module="all")
    _post(asha, "kill")
    assert asyncio.run(env.policy.paused_reason("bo", ModuleName.APPLY)) is None
    assert not asyncio.run(env.policy.kill_switch.is_engaged("bo"))
    bo = server_client(server_app, BO.tailscale_login)
    assert "Stop everything" in bo.get("/controls").text


def test_paused_module_refuses_charge(laptop: TestClient, env: Env) -> None:
    _post(laptop, "pause", module="apply")
    with pytest.raises(ModulePaused):
        asyncio.run(env.policy.authorize(_submit_request()))


# --------------------------------------------------------------------------- run reports (H5, T4)


class StaticRunReports:
    """A :class:`~snoozehire.console.ports.RunReports` with one stored run per member,
    described the way the real run log describes it."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def recent_runs(self, member_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        self.asked.append(member_id)
        run: dict[str, Any] = {
            "module": "apply",
            "status": "finished",
            "started_at": datetime(2026, 11, 30, 17, 30, tzinfo=UTC),
            "summary": {
                "applied": 0,
                "parked": {"captcha": 1},
                "errors": 0,
                "jobs_done": 1,
                "jobs_expected": 1,
                "estimate": {"input_tokens": 2000},
            },
            "usage": {"input_tokens": 1500, "output_tokens": 300, "cost_usd": 0.12},
        }
        return [{**run, "text": describe_run(run)}][:limit]


def test_page_lists_recent_run_reports(env: Env, laptop_settings: ConsoleSettings) -> None:
    """H5/T4: the run controls show what the member's recent runs did."""
    reports = StaticRunReports()
    deps = dataclasses.replace(env.deps, runs=reports)
    page = laptop_client(create_app(deps, laptop_settings)).get("/controls").text
    assert reports.asked == ["asha"]  # only the signed-in member's runs (TM2)
    assert "Recent runs" in page
    assert "apply finished: 0 applied; parked 1 (captcha 1); 0 errors" in page
    assert "tokens 2k in / 300 out (estimated 2k in)" in page
    assert "about $0.12 API-equivalent" in page


def test_page_without_a_run_log_hides_the_section(laptop: TestClient) -> None:
    assert "Recent runs" not in laptop.get("/controls").text
