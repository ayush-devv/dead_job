"""The live view (``/live``, ``/live/state``): signed-in members only, their own jobs
only, fixed plain-language labels, and a page the CSP allows (no inline script)."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

from fastapi.testclient import TestClient

from snoozehire.console import app as console_app
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from snoozehire.live import LiveBoard
from tests.console.conftest import Env, laptop_client, seed, server_client

_S = LifecycleState
STATIC = Path(console_app.__file__).parent / "static" / "live"
TEMPLATE = Path(console_app.__file__).parent / "templates" / "live.html"


def _client(env: Env, settings: ConsoleSettings, board: LiveBoard) -> TestClient:
    return laptop_client(create_app(dataclasses.replace(env.deps, live=board), settings))


def test_the_page_and_its_state_need_a_signed_in_member(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    app = create_app(dataclasses.replace(env.deps, live=LiveBoard()), laptop_settings)
    with laptop_client(app, sign_in=False) as anonymous:
        assert anonymous.get("/live").status_code in {303, 401}
        assert anonymous.get("/live/state").status_code in {303, 401}


def test_the_state_shows_the_members_jobs_and_the_engines_steps(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    working = seed(env.store, "asha", "Backend Engineer", "Globex Labs", state=_S.PREPARED)
    seed(env.store, "asha", "SDE I", "Initech", state=_S.SUBMITTED)
    seed(
        env.store,
        "asha",
        "Data Engineer",
        "Northwind",
        state=_S.PREPARED,
        parked=ParkInfo(reason=ParkReason.NEEDS_ANSWER, detail="no saved answer for: Prefix"),
    )
    seed(env.store, "asha", "Skipped Role", "Skipco", state=_S.SCREENED_SKIPPED)
    board = LiveBoard()
    board.publish("asha", working.id, "stage", "ats_round_2", "ok", score=92.4)
    board.for_job("asha", working.id)("goto", "ok", "careers.globex.example")
    with _client(env, laptop_settings, board) as client:
        state = client.get("/live/state").json()
        later = client.get(f"/live/state?after={state['seq']}").json()
    assert state["active"] == working.id
    kinds = {b["company"]: b["kind"] for b in state["buildings"]}
    assert kinds == {"Globex Labs": "working", "Northwind": "parked", "Initech": "applied"}
    assert state["buildings"][0]["company"] == "Globex Labs"  # the job being worked on first
    assert [e["label"] for e in state["events"]] == [
        "Tailoring the resume (round 2): ATS score 92%",
        "Opening careers.globex.example",
    ]
    assert state["counts"] == {"applied": 1, "needs_you": 1, "queued": 2, "found": 4}
    assert later["events"] == []
    assert later["seq"] == state["seq"]


def test_each_member_sees_only_their_own(env: Env, server_settings: ConsoleSettings) -> None:
    job = seed(env.store, "asha", "Backend Engineer", "Globex Labs", state=_S.PREPARED)
    board = LiveBoard()
    board.publish("asha", job.id, "stage", "apply", "started")
    app = create_app(dataclasses.replace(env.deps, live=board), server_settings)
    with server_client(app, "bo.test@example.com") as bo:
        state = bo.get("/live/state").json()
    assert state["buildings"] == []
    assert state["events"] == []
    assert state["active"] is None


def test_without_a_board_the_view_shows_job_states_only(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    seed(env.store, "asha", "SDE I", "Initech", state=_S.SUBMITTED)
    with laptop_client(create_app(env.deps, laptop_settings)) as client:
        state = client.get("/live/state").json()
        page = client.get("/live")
        sheet = client.get("/sheet").text
    assert state["live"] is False
    assert [b["kind"] for b in state["buildings"]] == ["applied"]
    assert page.status_code == 200
    assert 'href="/live"' in sheet  # in the main menu


def test_the_page_is_csp_friendly_and_its_assets_are_vendored() -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    scripts = re.findall(r"<script\b([^>]*)>", html)
    assert scripts == [' type="module" src="/static/live/live.js"']  # no inline script
    assert "style=" not in html
    for path in (
        "live.js",
        "live.css",
        "vendor/three/three.module.min.js",
        "vendor/three/LICENSE",
        "vendor/three/addons/loaders/GLTFLoader.js",
        "vendor/three/addons/utils/BufferGeometryUtils.js",
        "models/city/LICENSE.txt",
        "models/city/citybits_texture.png",
        "models/hero/character-female-b.glb",
        "models/hero/Textures/colormap.png",
        "models/hero/License.txt",
        "models/town/License.txt",
    ):
        assert (STATIC / path).is_file(), path
    for addon in (STATIC / "vendor/three/addons").rglob("*.js"):
        assert "from 'three'" not in addon.read_text(encoding="utf-8"), addon
    for gltf in (STATIC / "models/city").glob("*.gltf"):
        assert '"data:' not in gltf.read_text(encoding="utf-8"), (
            gltf
        )  # the CSP blocks data: fetches


def test_events_carry_the_company_and_a_restart_starts_again(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    """Seen live: after an engine restart the board's step numbers started again below
    the page's cursor, so the page saw no new steps. A cursor past the newest step
    starts again from the first, and the board's epoch tells the page it restarted.
    Every event names its company, also for a job not drawn as a shop."""
    closed = seed(env.store, "asha", "SDE", "Closedco", state=_S.SCREENED_SKIPPED)
    board = LiveBoard()
    board.publish("asha", closed.id, "done", "job", "closed")
    with _client(env, laptop_settings, board) as client:
        stale = client.get("/live/state?after=999").json()
    assert [e["company"] for e in stale["events"]] == ["Closedco"]
    assert stale["epoch"] == board.epoch
    assert LiveBoard().epoch != board.epoch
