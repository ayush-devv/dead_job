"""Settings page: caps, run window, autonomy, dry run, validated as a whole (G2, H4, H6)."""

from __future__ import annotations

import asyncio
from datetime import time

from fastapi.testclient import TestClient

from snoozehire.console.routes.settings import CAP_FIELDS
from snoozehire.contracts.config import CapsConfig, SnoozeHireConfig
from tests.console.conftest import Env, csrf_of


def _config(env: Env) -> SnoozeHireConfig:
    config = asyncio.run(env.configs.load("asha"))
    assert config is not None
    return config


def _form(token: str, **overrides: str | list[str]) -> dict[str, str | list[str]]:
    data: dict[str, str | list[str]] = {"csrf_token": token}
    for name in CAP_FIELDS:
        data[f"caps.{name}"] = str(getattr(CapsConfig(), name))
    for name in ("submit", "otp", "outreach_send"):
        data[f"autonomy.{name}"] = "on"
    data.update(overrides)
    return data


def test_page_shows_every_cap_and_switch(laptop: TestClient) -> None:
    page = laptop.get("/settings").text
    for name in CAP_FIELDS:
        assert f'name="caps.{name}"' in page
    for name in ("submit", "otp", "account_creation", "portal_sign_in", "outreach_send"):
        assert f'name="autonomy.{name}"' in page


def test_save_caps_autonomy_window_and_dry_run(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/settings")
    response = laptop.post(
        "/settings",
        data=_form(
            token,
            **{
                "caps.applications_per_day": "10",
                "caps.bounce_pause_rate": "0.1",
                "autonomy.account_creation": "on",
                "dry_run": "on",
                "timezone": "Asia/Kolkata",
                "window.enabled": "on",
                "window.start": "23:00",
                "window.end": "05:30",
                "window.timezone": "Asia/Kolkata",
                "window.days": ["0", "1", "2"],
                "window.keep_awake": "on",
            },
        ),
    )
    assert response.status_code == 303
    config = _config(env)
    assert config.caps.applications_per_day == 10
    assert config.caps.bounce_pause_rate == 0.1
    assert config.autonomy.account_creation is True
    assert config.autonomy.portal_sign_in is False
    assert config.dry_run is True
    window = config.run_window
    assert window is not None
    assert (window.start, window.end, window.days) == (time(23, 0), time(5, 30), [0, 1, 2])
    event = next(e for e in env.audit.events if e.action == "console.settings.update")
    changed = event.details["changed"]
    assert isinstance(changed, list)
    assert {"caps", "autonomy", "run_window", "dry_run"} <= set(changed)


def test_turning_autonomy_off(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/settings")
    data = _form(token)
    del data["autonomy.submit"]
    laptop.post("/settings", data=data)
    assert _config(env).autonomy.submit is False


def test_invalid_values_are_reported_and_nothing_saved(laptop: TestClient, env: Env) -> None:
    before = _config(env)
    token = csrf_of(laptop, "/settings")
    response = laptop.post(
        "/settings",
        data=_form(
            token,
            **{
                "caps.applications_per_day": "5000",
                "caps.email_spacing_seconds_min": "500",
                "timezone": "Mars/Olympus",
                "window.enabled": "on",
                "window.start": "late",
            },
        ),
    )
    assert response.status_code == 422
    assert "Nothing was saved" in response.text
    assert "applications_per_day" in response.text
    assert "unknown time zone" in response.text
    assert _config(env) == before


def test_window_disabled_clears_it(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/settings")
    laptop.post(
        "/settings",
        data=_form(
            token,
            **{
                "window.enabled": "on",
                "window.start": "22:00",
                "window.end": "06:00",
                "window.days": ["5", "6"],
            },
        ),
    )
    assert _config(env).run_window is not None
    token = csrf_of(laptop, "/settings")
    laptop.post("/settings", data=_form(token))
    assert _config(env).run_window is None


def test_settings_for_member_without_config_start_from_defaults(
    laptop: TestClient, env: Env
) -> None:
    env.configs._configs.clear()  # pyright: ignore[reportPrivateUsage]
    assert "caps.applications_per_day" in laptop.get("/settings").text
    token = csrf_of(laptop, "/settings")
    assert laptop.post("/settings", data=_form(token)).status_code == 303
    assert _config(env).member_id == "asha"


# --------------------------------------------------------------------------- resume (ON5, C11)


def _tracks_form(token: str, **overrides: str) -> dict[str, str]:
    data = {
        "csrf_token": token,
        "resume.output_format": "docx",
        "resume.template": "builtin-ats",
        "track.0.id": "backend",
        "track.0.name": "Backend",
        "track.0.include": "Python, FastAPI, backend",
        "track.0.exclude": "PyTorch",
        "track.0.facts": "bullet-1, bullet-2",
        "track.1.id": "",
        "track.1.name": "AI / ML",
        "track.1.include": "PyTorch, LLM",
        "track.default": "1",
        "track.2.id": "",
        "track.2.name": "",
    }
    data.update(overrides)
    return data


def test_page_shows_the_resume_editor(laptop: TestClient) -> None:
    page = laptop.get("/settings").text
    assert 'action="/settings/resume"' in page
    for name in ("resume.output_format", "resume.template", "track.0.name", "track.0.include"):
        assert f'name="{name}"' in page


def test_save_resume_tracks_format_and_template(laptop: TestClient, env: Env) -> None:
    caps_before = _config(env).caps
    token = csrf_of(laptop, "/settings")

    response = laptop.post("/settings/resume", data=_tracks_form(token))

    assert response.status_code == 303
    resume = _config(env).resume
    assert resume.output_format.value == "docx"
    assert [(t.id, t.name, t.default) for t in resume.tracks] == [
        ("backend", "Backend", False),
        ("ai-ml", "AI / ML", True),  # an id made from the name; the blank row is dropped
    ]
    backend = resume.tracks[0]
    assert backend.include_keywords == ["Python", "FastAPI", "backend"]
    assert backend.exclude_keywords == ["PyTorch"]
    assert backend.fact_ids == ["bullet-1", "bullet-2"]
    assert _config(env).caps == caps_before  # only the resume section changes
    event = next(e for e in env.audit.events if e.action == "console.settings.resume")
    assert event.details["tracks"] == ["backend", "ai-ml"]
    page = laptop.get("/settings").text
    assert 'value="Python, FastAPI, backend"' in page  # shown again for editing


def test_the_other_settings_form_keeps_the_tracks(laptop: TestClient, env: Env) -> None:
    laptop.post("/settings/resume", data=_tracks_form(csrf_of(laptop, "/settings")))
    laptop.post("/settings", data=_form(csrf_of(laptop, "/settings"), dry_run="on"))
    config = _config(env)
    assert config.dry_run is True
    assert [t.id for t in config.resume.tracks] == ["backend", "ai-ml"]


def test_removing_a_track(laptop: TestClient, env: Env) -> None:
    laptop.post("/settings/resume", data=_tracks_form(csrf_of(laptop, "/settings")))
    token = csrf_of(laptop, "/settings")
    laptop.post("/settings/resume", data=_tracks_form(token, **{"track.0.remove": "on"}))
    assert [t.id for t in _config(env).resume.tracks] == ["ai-ml"]


def test_invalid_resume_settings_are_reported_and_nothing_saved(
    laptop: TestClient, env: Env
) -> None:
    before = _config(env)
    token = csrf_of(laptop, "/settings")
    response = laptop.post(
        "/settings/resume",
        data=_tracks_form(
            token, **{"resume.template": "../ravi/cv.tex", "resume.output_format": "pdf"}
        ),
    )
    assert response.status_code == 422
    assert "Nothing was saved" in response.text
    assert "templates folder" in response.text
    assert _config(env) == before


def test_a_template_must_match_the_output_format(laptop: TestClient, env: Env) -> None:
    before = _config(env)
    token = csrf_of(laptop, "/settings")
    response = laptop.post(
        "/settings/resume", data=_tracks_form(token, **{"resume.template": "cv.tex"})
    )  # a .tex template with DOCX output
    assert response.status_code == 422
    assert _config(env) == before
