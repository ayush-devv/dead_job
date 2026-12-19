"""Needs attention: resolve, skip and confirm actions, H9 resume, member scoping (E2, H9, R1)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from snoozehire.app.answers import FileWaitingAnswers
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.connectors import Notification, NotificationKind
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.profile import FileQaBankStore, WaitingQuestions
from tests.console.conftest import (
    ASHA,
    BO,
    Env,
    csrf_of,
    laptop_client,
    seed,
    server_client,
)
from tests.console.fakes import RecordingRunController

_S = LifecycleState


def _parked(reason: ParkReason = ParkReason.SIGN_IN_REQUIRED, step: str = "fill_form") -> ParkInfo:
    return ParkInfo(
        reason=reason, detail="the portal asked to sign in", action="sign in", step=step
    )


def test_page_lists_parked_unknown_and_alerts(laptop: TestClient, env: Env) -> None:
    seed(env.store, "asha", "Parked Role", "Acme Testbed", parked=_parked())
    seed(env.store, "asha", "Unknown Role", "Beta Testbed", state=_S.UNKNOWN)
    seed(env.store, "asha", "Fine Role", "Gamma Testbed", state=_S.SUBMITTED)
    asyncio.run(
        env.dispatcher.notify(
            Notification(
                member_id="asha", kind=NotificationKind.INTERVIEW, title="Interview invite"
            )
        )
    )
    page = laptop.get("/attention").text
    assert "Parked Role" in page
    assert "sign in" in page
    assert "fill_form" in page
    assert "Unknown Role" in page
    assert "It was submitted" in page
    assert "Fine Role" not in page
    assert "Interview invite" in page


def test_resume_unparks_and_hands_step_to_spine(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.PREPARED, parked=_parked())
    token = csrf_of(laptop, "/attention")
    response = laptop.post(
        f"/attention/{opp.id}/resolve",
        data={"action": "resume", "note": "signed in again", "csrf_token": token},
    )
    assert response.status_code == 303
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.parked is None
    park = {"reason": "sign_in_required", "detail": "the portal asked to sign in"}
    assert env.runner.resumed == [
        ("asha", opp.id, "fill_form", {"note": "signed in again", **park})
    ]
    assert "console.attention.resume" in env.actions()


def test_resume_needs_answer_requires_answer(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", parked=_parked(ParkReason.NEEDS_ANSWER))
    token = csrf_of(laptop, "/attention")
    page = laptop.get("/attention").text
    assert 'name="answer"' in page
    laptop.post(f"/attention/{opp.id}/resolve", data={"action": "resume", "csrf_token": token})
    assert env.runner.resumed == []
    assert "needs your answer" in laptop.get("/attention").text
    laptop.post(
        f"/attention/{opp.id}/resolve",
        data={"action": "resume", "answer": "30 days", "csrf_token": token},
    )
    # The answer goes with the park's reason and question, so it is saved (ON8).
    assert env.runner.resumed[0][3] == {
        "answer": "30 days",
        "reason": "needs_answer",
        "detail": "the portal asked to sign in",
    }


def test_resume_is_refused_while_kill_switch_is_on(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", parked=_parked())
    asyncio.run(env.policy.kill_switch.engage(member_id=None, reason="test", actor="admin:admin"))
    token = csrf_of(laptop, "/attention")
    laptop.post(f"/attention/{opp.id}/resolve", data={"action": "resume", "csrf_token": token})
    assert env.runner.resumed == []
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.parked is not None
    assert "kill switch is on" in laptop.get("/attention").text


def test_resume_of_unparked_job_is_refused(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.UNKNOWN)
    token = csrf_of(laptop, "/attention")
    laptop.post(f"/attention/{opp.id}/resolve", data={"action": "resume", "csrf_token": token})
    assert env.runner.resumed == []


def test_skip_before_submit_marks_skipped(laptop: TestClient, env: Env) -> None:
    opp = seed(
        env.store, "asha", "SDE", "Acme Testbed", state=_S.SCREENED_ELIGIBLE, parked=_parked()
    )
    token = csrf_of(laptop, "/attention")
    laptop.post(f"/attention/{opp.id}/resolve", data={"action": "skip", "csrf_token": token})
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.state is _S.SCREENED_SKIPPED
    assert stored.parked is None
    history = asyncio.run(env.store.history("asha", opp.id))
    assert history[-1].actor == "member:asha"


def test_skip_after_submit_withdraws(server_app: FastAPI, env: Env) -> None:
    opp = seed(
        env.store,
        "asha",
        "SDE",
        "Acme Testbed",
        state=_S.SUBMITTED,
        parked=_parked(ParkReason.ACCOUNT_WARNING),
    )
    client = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(client, "/attention")
    client.post(f"/attention/{opp.id}/resolve", data={"action": "skip", "csrf_token": token})
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.state is _S.WITHDRAWN


def test_skip_of_terminal_job_is_refused(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.REJECTED, parked=_parked())
    token = csrf_of(laptop, "/attention")
    laptop.post(f"/attention/{opp.id}/resolve", data={"action": "skip", "csrf_token": token})
    assert "cannot be skipped" in laptop.get("/attention").text


def test_confirm_submitted_moves_unknown_to_submitted(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.UNKNOWN)
    token = csrf_of(laptop, "/attention")
    laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "confirm_submitted", "csrf_token": token}
    )
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.state is _S.SUBMITTED
    assert stored.applied_at is not None
    assert env.runner.resumed == []  # never retried (R1)


def test_confirm_submitted_only_for_unknown(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.PREPARED, parked=_parked())
    token = csrf_of(laptop, "/attention")
    laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "confirm_submitted", "csrf_token": token}
    )
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.state is _S.PREPARED


def _gate_grant(env: Env, opportunity_id: str) -> IdempotencyKey:
    """A submit grant a crashed run left "reserved" (authorised, never completed)."""
    key = IdempotencyKey.for_submit("asha", opportunity_id)
    asyncio.run(
        env.policy.authorize(
            SideEffectRequest(
                kind=SideEffectKind.SUBMIT_APPLICATION,
                member_id="asha",
                module=ModuleName.APPLY,
                opportunity_id=opportunity_id,
                idempotency_key=key,
                charges=[BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY)],
                reason="gated submit",
            )
        )
    )
    return key


def _unconfirmed() -> ParkInfo:
    return ParkInfo(reason=ParkReason.UNCONFIRMED_SUBMIT, detail="engine stopped mid-submit")


def test_confirm_submitted_finishes_the_reserved_submit_key(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.UNKNOWN, parked=_unconfirmed())
    key = _gate_grant(env, opp.id)
    token = csrf_of(laptop, "/attention")
    laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "confirm_submitted", "csrf_token": token}
    )
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.state is _S.SUBMITTED
    assert stored.parked is None
    assert asyncio.run(env.policy.key_status("asha", key)) == "done"  # R1: used for good


def test_confirm_submitted_consumes_an_unused_key(laptop: TestClient, env: Env) -> None:
    # A crash before the BF2 backstop recorded a hidden submit leaves no key at all.
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.UNKNOWN)
    token = csrf_of(laptop, "/attention")
    laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "confirm_submitted", "csrf_token": token}
    )
    key = IdempotencyKey.for_submit("asha", opp.id)
    assert asyncio.run(env.policy.key_status("asha", key)) == "done"
    assert [r.opportunity_id for r in env.policy.performed] == [opp.id]


def test_not_submitted_releases_the_key_and_prepares_again(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.UNKNOWN, parked=_unconfirmed())
    key = _gate_grant(env, opp.id)
    daily = ("asha", BudgetKind.APPLICATIONS_PER_DAY, None)
    assert env.policy.used[daily] == 1
    token = csrf_of(laptop, "/attention")
    response = laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "not_submitted", "csrf_token": token}
    )
    assert response.status_code == 303
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.state is _S.PREPARED  # the next run applies again
    assert stored.parked is None
    assert asyncio.run(env.policy.key_status("asha", key)) is None
    assert env.policy.used[daily] == 0  # the daily cap is refunded


def test_not_submitted_is_refused_when_the_engine_saw_a_confirmation(
    laptop: TestClient, env: Env
) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", state=_S.UNKNOWN)
    key = _gate_grant(env, opp.id)
    grant = asyncio.run(env.policy.authorization_for_key("asha", key))
    assert grant is not None
    asyncio.run(env.policy.complete(grant, SideEffectOutcome.DONE))
    token = csrf_of(laptop, "/attention")
    laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "not_submitted", "csrf_token": token}
    )
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.state is _S.UNKNOWN
    assert asyncio.run(env.policy.key_status("asha", key)) == "done"
    assert "cannot be released" in laptop.get("/attention").text


def test_unknown_items_offer_both_answers(laptop: TestClient, env: Env) -> None:
    seed(env.store, "asha", "Unknown Role", "Beta Testbed", state=_S.UNKNOWN)
    page = laptop.get("/attention").text
    assert 'value="confirm_submitted"' in page
    assert 'value="not_submitted"' in page


def test_htmx_resolve_returns_fragment(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", parked=_parked())
    token = csrf_of(laptop, "/attention")
    response = laptop.post(
        f"/attention/{opp.id}/resolve",
        data={"action": "resume"},
        headers={"HX-Request": "true", "X-CSRF-Token": token},
    )
    assert response.status_code == 200
    assert response.text.startswith("<article")
    assert "Resumed Acme Testbed: SDE." in response.text


def test_unknown_action_is_400(laptop: TestClient, env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", parked=_parked())
    token = csrf_of(laptop, "/attention")
    response = laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "submit", "csrf_token": token}
    )
    assert response.status_code == 400


def test_member_cannot_resolve_another_members_job(server_app: FastAPI, env: Env) -> None:
    theirs = seed(env.store, "bo", "Bo Role", "Hidden Testbed", parked=_parked())
    asha = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(asha, "/attention")
    for action in ("resume", "skip", "confirm_submitted", "not_submitted"):
        response = asha.post(
            f"/attention/{theirs.id}/resolve", data={"action": action, "csrf_token": token}
        )
        assert response.status_code == 404
    stored = asyncio.run(env.store.get("bo", theirs.id))
    assert stored is not None
    assert stored.parked is not None
    assert env.runner.resumed == []
    bo = server_client(server_app, BO.tailscale_login)
    assert "Bo Role" in bo.get("/attention").text
    assert "Bo Role" not in asha.get("/attention").text


def test_dismiss_alert(laptop: TestClient, env: Env) -> None:
    asyncio.run(
        env.dispatcher.notify(
            Notification(member_id="asha", kind=NotificationKind.PARKED, title="Job parked")
        )
    )
    record = asyncio.run(env.log.recent("asha"))[0]
    token = csrf_of(laptop, "/attention")
    response = laptop.post(f"/attention/alerts/{record.id}/dismiss", data={"csrf_token": token})
    assert response.status_code == 303
    assert "Job parked" not in laptop.get("/attention").text
    missing = laptop.post("/attention/alerts/ntf-999/dismiss", data={"csrf_token": token})
    assert missing.status_code == 404


def test_member_cannot_dismiss_another_members_alert(server_app: FastAPI, env: Env) -> None:
    asyncio.run(
        env.dispatcher.notify(
            Notification(member_id="bo", kind=NotificationKind.OFFER, title="Bo offer")
        )
    )
    record = asyncio.run(env.log.recent("bo"))[0]
    asha = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(asha, "/attention")
    response = asha.post(f"/attention/alerts/{record.id}/dismiss", data={"csrf_token": token})
    assert response.status_code == 404
    assert asyncio.run(env.log.recent("bo"))


class _BrokenRunner(RecordingRunController):
    async def resume_parked(
        self,
        member_id: str,
        opportunity_id: str,
        *,
        step: str | None,
        inputs: Mapping[str, str],
    ) -> None:
        msg = "spine unavailable"
        raise RuntimeError(msg)


def test_resume_reparks_when_the_spine_refuses(env: Env, laptop_settings: ConsoleSettings) -> None:
    deps = dataclasses.replace(env.deps, runner=_BrokenRunner())
    client = laptop_client(create_app(deps, laptop_settings))
    opp = seed(env.store, "asha", "SDE", "Acme Testbed", parked=_parked())
    token = csrf_of(client, "/attention")
    client.post(f"/attention/{opp.id}/resolve", data={"action": "resume", "csrf_token": token})
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.parked is not None
    assert stored.parked.step == "fill_form"
    assert "it stays parked" in client.get("/attention").text
    assert env.audit.events[-1].outcome == "failed"


def test_a_question_skipped_on_naukri_is_answered_once_for_next_time(
    env: Env, laptop_settings: ConsoleSettings, tmp_path: Path
) -> None:
    """ON8: a question Naukri asked after the Apply click went out, skipped there for
    want of a saved answer, waits in Needs attention; the answer goes to the Q&A bank."""
    qa_banks = FileQaBankStore(tmp_path)
    WaitingQuestions(tmp_path).add(
        "asha", "Describe your favourite side project in one line", "Globex: Backend (Naukri)"
    )
    deps = dataclasses.replace(env.deps, waiting=FileWaitingAnswers(qa_banks))
    client = laptop_client(create_app(deps, laptop_settings))
    page = client.get("/attention").text
    assert "Describe your favourite side project in one line" in page
    assert "Globex: Backend (Naukri) (skipped there, sent without it)" in page
    token = csrf_of(client, "/attention")
    response = client.post(
        "/attention/answer",
        data={
            "csrf_token": token,
            "question": "Describe your favourite side project in one line",
            "answer": "A paper-trading bot",
        },
    )
    assert response.status_code in {200, 303}
    assert "Saved your answer for the next jobs" in client.get("/attention").text
    bank = qa_banks.load("asha")
    found = bank.find("Describe your favourite side project in one line")
    assert found is not None
    assert "side project" not in client.get("/attention").text


def test_the_daily_todo_is_shown_first(env: Env, laptop: TestClient) -> None:
    """The morning to-do (spine/todo.py) heads Needs attention: a LinkedIn CAPTCHA with
    its link (a careers site's is the engine's to retry or skip), sign-in with the exact
    command."""
    seed(
        env.store,
        "asha",
        "SDE I",
        "Globex",
        state=LifecycleState.PREPARED,
        url="https://www.linkedin.com/jobs/view/1/",
        parked=ParkInfo(reason=ParkReason.CAPTCHA, detail="a CAPTCHA"),
    )
    seed(
        env.store,
        "asha",
        "SDE II",
        "Initech",
        state=LifecycleState.PREPARED,
        url="https://initech.example/jobs/2",
        parked=ParkInfo(reason=ParkReason.SIGN_IN_REQUIRED, detail="sign in"),
    )
    page = laptop.get("/attention").text
    assert "Your 5-minute to-do" in page
    assert page.index("Your 5-minute to-do") < page.index("Globex · SDE I")
    assert 'href="https://www.linkedin.com/jobs/view/1/"' in page
    assert "snoozehire vault account add initech.example --email &lt;your sign-in email&gt;" in page


def test_no_todo_when_nothing_is_human_only(env: Env, laptop: TestClient) -> None:
    seed(
        env.store,
        "asha",
        "SDE I",
        "Globex",
        state=LifecycleState.PREPARED,
        parked=ParkInfo(reason=ParkReason.STUCK, detail="loop"),
    )
    assert "Your 5-minute to-do" not in laptop.get("/attention").text
