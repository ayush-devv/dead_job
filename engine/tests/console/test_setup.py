"""The setup wizard: every step saves validated config; secrets only reach the vault
(ON1, ON6, TM3, TM4, G2, SEC1)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from snoozehire.console.ports import ProposedFact
from snoozehire.console.routes.setup import CLAUDE_TOKEN_SECRET, CONSOLE_SEARCH, STEPS
from snoozehire.contracts.config import RemoteMode, RoleFamily, SnoozeHireConfig
from snoozehire.contracts.connectors import ConnectorHealth
from snoozehire.contracts.jobs import LifecycleState, Opportunity, SalaryInterval, SourceKind
from snoozehire.contracts.resume import ImportFormat, Level
from snoozehire.screening.history import PRIOR_APPLIED_AT
from tests.console.conftest import ASHA, Env, csrf_of, server_client

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "console"
CLAUDE_TOKEN = "sk-ant-oat01-SYNTHETICtokenFORtests0123456789"
APP_PASSWORD = "abcd efgh ijkl mnop"


def _config(env: Env, member_id: str = "asha") -> SnoozeHireConfig:
    config = asyncio.run(env.configs.load(member_id))
    assert config is not None
    return config


def test_index_lists_every_step(laptop: TestClient) -> None:
    page = laptop.get("/setup").text
    for step in STEPS:
        assert f'href="/setup/{step.slug}"' in page
    assert "Finish the required steps" in page


def test_unknown_step_is_404(laptop: TestClient) -> None:
    assert laptop.get("/setup/teleport").status_code == 404
    token = csrf_of(laptop, "/setup")
    assert laptop.post("/setup/teleport", data={"csrf_token": token}).status_code == 404


def test_resume_upload_imports_and_shows_summary(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/resume")
    content = (FIXTURES / "asha_test_resume.md").read_bytes()
    response = laptop.post(
        "/setup/resume",
        data={"csrf_token": token},
        files={"resume": ("../../etc/asha_test_resume.md", content, "text/markdown")},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/setup/roles"
    assert env.resumes.imports == [
        ("asha", "asha_test_resume.md", len(content), ImportFormat.MARKDOWN)
    ]
    page = laptop.get("/setup/resume").text
    assert "Imported: asha_test_resume.md" in page
    assert "3 facts found" in page
    assert "FastAPI" in page
    event = next(e for e in env.audit.events if e.action == "console.resume.import")
    assert event.details["format"] == "markdown"


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("resume.exe", b"MZ...", "Upload a PDF"),
        ("resume.pdf", b"not a pdf", "not a PDF"),
        ("resume.docx", b"plain text", "not a DOCX"),
        ("resume.md", b"", "empty"),
        ("resume.txt", b"UNREADABLE", "Could not read the resume"),
    ],
)
def test_resume_upload_rejects_bad_files(
    laptop: TestClient, env: Env, name: str, content: bytes, message: str
) -> None:
    token = csrf_of(laptop, "/setup/resume")
    response = laptop.post(
        "/setup/resume", data={"csrf_token": token}, files={"resume": (name, content, "x/y")}
    )
    assert response.status_code == 422
    assert message in response.text
    assert env.resumes.imports == []


def test_resume_upload_size_limit(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/resume")
    big = b"%PDF-" + b"0" * (5 * 1024 * 1024)
    response = laptop.post(
        "/setup/resume",
        data={"csrf_token": token},
        files={"resume": ("big.pdf", big, "application/pdf")},
    )
    assert response.status_code == 422
    assert "larger than 5 MB" in response.text
    assert env.resumes.imports == []


def test_resume_upload_needs_csrf(laptop: TestClient, env: Env) -> None:
    response = laptop.post(
        "/setup/resume", files={"resume": ("r.md", b"- Python", "text/markdown")}
    )
    assert response.status_code == 403
    assert env.resumes.imports == []


_AI_FACTS = [
    ProposedFact(id="ai-skill-1", kind="skill", text="Kafka", source="l5"),
    ProposedFact(id="ai-skill-2", kind="skill", text="<b>Terraform</b>", source="l5"),
]
_AI_REFUSED = [
    ProposedFact(
        kind="skill", text="Kubernetes", source="line 5", reason="its words are not in the lines"
    )
]


def _upload_with_ai(laptop: TestClient, env: Env) -> None:
    env.resumes.ai_facts = list(_AI_FACTS)
    env.resumes.ai_rejected = list(_AI_REFUSED)
    token = csrf_of(laptop, "/setup/resume")
    response = laptop.post(
        "/setup/resume",
        data={"csrf_token": token},
        files={"resume": ("asha.md", b"- Python\n", "text/markdown")},
    )
    assert response.status_code == 303
    # ON1: the AI's facts wait for the member on the resume page.
    assert response.headers["location"] == "/setup/resume"


def test_ai_facts_are_listed_for_the_member_to_confirm(laptop: TestClient, env: Env) -> None:
    _upload_with_ai(laptop, env)
    page = laptop.get("/setup/resume").text
    assert "The AI also found these in your resume" in page
    assert 'name="keep" value="ai-skill-1" checked' in page
    assert 'name="keep" value="ai-skill-2" checked' in page
    # Model output is shown as text, never as markup.
    assert "&lt;b&gt;Terraform&lt;/b&gt;" in page
    assert "<b>Terraform</b>" not in page
    # The refused suggestion is shown with its reason and cannot be ticked.
    assert "Kubernetes" in page
    assert "its words are not in the lines" in page
    assert 'value="Kubernetes"' not in page
    event = next(e for e in env.audit.events if e.action == "console.resume.import")
    assert (event.details["ai_proposed"], event.details["ai_refused"]) == (2, 1)


def test_only_the_ticked_ai_facts_are_saved(laptop: TestClient, env: Env) -> None:
    _upload_with_ai(laptop, env)
    token = csrf_of(laptop, "/setup/resume")
    response = laptop.post(
        "/setup/resume/confirm",
        data={"csrf_token": token, "keep": ["ai-skill-1", "ai-skill-404"], "action": "save"},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/setup/roles"
    assert env.resumes.kept == [("asha", ["ai-skill-1"])]
    page = laptop.get("/setup/resume").text
    assert "1 more fact(s) the AI found were added" in page
    assert 'name="keep"' not in page
    event = next(e for e in env.audit.events if e.action == "console.resume.confirm")
    assert (event.details["offered"], event.details["kept"]) == (2, 1)
    assert "Kafka" not in str(event.details)  # counts only, never fact text


def test_adding_none_of_the_ai_facts_saves_nothing(laptop: TestClient, env: Env) -> None:
    _upload_with_ai(laptop, env)
    token = csrf_of(laptop, "/setup/resume")
    response = laptop.post(
        "/setup/resume/confirm",
        data={"csrf_token": token, "keep": ["ai-skill-1"], "action": "discard"},
    )
    assert response.status_code == 303
    assert env.resumes.kept == [("asha", [])]
    # Nothing waits any more: a second confirm is refused with a message.
    token = csrf_of(laptop, "/setup/resume")
    again = laptop.post("/setup/resume/confirm", data={"csrf_token": token, "keep": "ai-skill-1"})
    assert again.headers["location"] == "/setup/resume"
    assert "No facts from the AI are waiting" in laptop.get("/setup/resume").text


def test_confirming_and_reading_with_ai_need_csrf(laptop: TestClient, env: Env) -> None:
    _upload_with_ai(laptop, env)
    assert laptop.post("/setup/resume/confirm", data={"keep": "ai-skill-1"}).status_code == 403
    assert laptop.post("/setup/resume/ai").status_code == 403
    assert env.resumes.kept == []
    assert env.resumes.ai_reads == []


def test_read_with_ai_reads_the_kept_upload_again(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/resume")
    missing = laptop.post("/setup/resume/ai", data={"csrf_token": token})
    assert missing.headers["location"] == "/setup/resume"
    assert "Upload your resume first" in laptop.get("/setup/resume").text
    token = csrf_of(laptop, "/setup/resume")
    laptop.post(
        "/setup/resume",
        data={"csrf_token": token},
        files={"resume": ("asha.md", b"- Python\n", "text/markdown")},
    )
    page = laptop.get("/setup/resume").text
    # Before the Claude token is saved the page points to that step first.
    assert "Read it with AI" in page
    assert 'href="/setup/claude"' in page
    env.resumes.ai_facts = list(_AI_FACTS)
    token = csrf_of(laptop, "/setup/resume")
    response = laptop.post("/setup/resume/ai", data={"csrf_token": token})
    assert response.status_code == 303
    assert env.resumes.ai_reads == ["asha"]
    assert 'name="keep" value="ai-skill-1" checked' in laptop.get("/setup/resume").text
    assert any(e.action == "console.resume.ai_read" for e in env.audit.events)


def test_roles_step_saves_search_and_screening(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/roles")
    response = laptop.post(
        "/setup/roles",
        data={
            "csrf_token": token,
            "keywords": "backend engineer, python developer, Backend Engineer",
            "role_families": ["backend", "full_stack"],
            "levels": ["sde_2"],
            "years_ceiling": "6",
        },
    )
    assert response.status_code == 303
    config = _config(env)
    search = next(s for s in config.searches if s.name == CONSOLE_SEARCH)
    assert search.keywords == ["backend engineer", "python developer"]
    assert search.levels == [Level.SDE_2]
    assert search.locations == ["Pune", "Hyderabad"]
    assert config.screening.role_families == [RoleFamily.BACKEND, RoleFamily.FULL_STACK]
    assert config.screening.years_ceiling == 6.0
    assert "console.setup.roles" in env.actions()


def test_roles_step_reports_validation_errors(laptop: TestClient, env: Env) -> None:
    before = _config(env)
    token = csrf_of(laptop, "/setup/roles")
    response = laptop.post(
        "/setup/roles", data={"csrf_token": token, "keywords": "", "levels": ["wizard"]}
    )
    assert response.status_code == 422
    assert "searches" in response.text or "levels" in response.text
    assert _config(env) == before


def test_locations_step_updates_console_search(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/roles")
    laptop.post("/setup/roles", data={"csrf_token": token, "keywords": "backend"})
    token = csrf_of(laptop, "/setup/locations")
    response = laptop.post(
        "/setup/locations",
        data={
            "csrf_token": token,
            "cities": "Bengaluru, Pune",
            "countries": "in",
            "remote": "anywhere",
            "unknown_location": "skip",
        },
    )
    assert response.status_code == 303
    config = _config(env)
    assert config.locations.cities == ["Bengaluru", "Pune"]
    assert config.locations.countries == ["IN"]
    assert config.locations.remote is RemoteMode.ANYWHERE
    search = next(s for s in config.searches if s.name == CONSOLE_SEARCH)
    assert search.locations == ["Bengaluru", "Pune"]


def test_locations_step_rejects_bad_country(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/locations")
    response = laptop.post("/setup/locations", data={"csrf_token": token, "countries": "India"})
    assert response.status_code == 422
    assert "ISO 3166" in response.text
    assert _config(env).locations.countries == ["IN"]


def test_salary_step_sets_and_clears_floor(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/salary")
    laptop.post(
        "/setup/salary",
        data={
            "csrf_token": token,
            "min_amount": "1,800,000",
            "currency": "inr",
            "interval": "year",
        },
    )
    floor = _config(env).screening.pay_floor
    assert floor is not None
    assert floor.min_amount == 1_800_000
    assert floor.currency == "INR"
    assert floor.interval is SalaryInterval.YEAR
    token = csrf_of(laptop, "/setup/salary")
    laptop.post("/setup/salary", data={"csrf_token": token, "min_amount": ""})
    assert _config(env).screening.pay_floor is None


def test_claude_token_goes_to_vault_only(
    laptop: TestClient, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    token = csrf_of(laptop, "/setup/claude")
    response = laptop.post("/setup/claude", data={"csrf_token": token, "token": CLAUDE_TOKEN})
    assert response.status_code == 303
    assert env.secrets.peek(f"vault://asha/{CLAUDE_TOKEN_SECRET}") == CLAUDE_TOKEN
    page = laptop.get("/setup/claude").text
    assert CLAUDE_TOKEN not in page
    assert "A token is stored" in page
    assert CLAUDE_TOKEN not in caplog.text
    assert all(CLAUDE_TOKEN not in e.model_dump_json() for e in env.audit.events)
    assert CLAUDE_TOKEN not in _config(env).model_dump_json()
    assert env.secrets.reads == []  # the console never reads a secret back


def test_claude_token_format_is_checked(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/claude")
    response = laptop.post(
        "/setup/claude", data={"csrf_token": token, "token": "has spaces in it, too short"}
    )
    assert response.status_code == 422
    assert "has spaces in it" not in response.text
    assert env.secrets.peek("vault://asha/claude/token") is None


def test_gmail_step_stores_password_and_enables_mail(
    laptop: TestClient, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    token = csrf_of(laptop, "/setup/gmail")
    response = laptop.post(
        "/setup/gmail",
        data={
            "csrf_token": token,
            "address": "asha.test@example.com",
            "app_password": APP_PASSWORD,
        },
    )
    assert response.status_code == 303
    config = _config(env)
    assert config.mail.enabled
    assert str(config.mail.address) == "asha.test@example.com"
    assert env.secrets.peek("vault://asha/mail/app_password") == "abcdefghijklmnop"
    stored = "abcdefghijklmnop"
    assert stored not in laptop.get("/setup/gmail").text
    assert stored not in caplog.text
    assert all(stored not in e.model_dump_json() for e in env.audit.events)
    assert env.secrets.reads == []


def test_gmail_step_rejects_bad_input(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/gmail")
    bad_address = laptop.post(
        "/setup/gmail", data={"csrf_token": token, "address": "nope", "app_password": APP_PASSWORD}
    )
    assert bad_address.status_code == 422
    bad_password = laptop.post(
        "/setup/gmail",
        data={"csrf_token": token, "address": "asha.test@example.com", "app_password": "short1"},
    )
    assert bad_password.status_code == 422
    assert "short1" not in bad_password.text
    assert not _config(env).mail.enabled
    assert env.secrets.peek("vault://asha/mail/app_password") is None


def test_linkedin_on_laptop_opens_local_browser(laptop: TestClient, env: Env) -> None:
    page = laptop.get("/setup/linkedin").text
    assert "Open the sign-in browser" in page
    assert "<iframe" not in page
    token = csrf_of(laptop, "/setup/linkedin")
    response = laptop.post("/setup/linkedin/open", data={"csrf_token": token})
    assert response.status_code == 303
    assert env.sign_in.opened == [("asha", "linkedin")]
    assert "A browser window opened" in laptop.get("/setup/linkedin").text


def test_linkedin_on_server_shows_member_novnc_view(server_app: FastAPI, env: Env) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    response = client.get("/setup/linkedin")
    assert (
        'src="https://snoozehire.example.ts.net:6080/vnc.html?path=members/asha"' in response.text
    )
    assert (
        "frame-src https://snoozehire.example.ts.net:6080"
        in response.headers["content-security-policy"]
    )


def test_linkedin_status_comes_from_health(laptop: TestClient, env: Env) -> None:
    env.health._member["asha"] = [ConnectorHealth(name="linkedin", ok=True)]  # pyright: ignore[reportPrivateUsage]
    assert "Your LinkedIn session looks healthy" in laptop.get("/setup/linkedin").text
    token = csrf_of(laptop, "/setup/linkedin")
    response = laptop.post("/setup/linkedin", data={"csrf_token": token})
    assert response.headers["location"] == "/setup/naukri"


def test_naukri_applying_turns_on_only_after_signing_in(laptop: TestClient, env: Env) -> None:
    page = laptop.get("/setup/naukri").text
    assert "Sign in to Naukri" in page
    assert "Not signed in to Naukri yet" in page
    token = csrf_of(laptop, "/setup/naukri")
    refused = laptop.post("/setup/naukri", data={"csrf_token": token, "enabled": "on"})
    assert refused.status_code == 422
    assert "Sign in to Naukri first" in refused.text
    env.health._member["asha"] = [ConnectorHealth(name="naukri", ok=True)]  # pyright: ignore[reportPrivateUsage]
    assert "You are signed in to Naukri" in laptop.get("/setup/naukri").text
    token = csrf_of(laptop, "/setup/naukri")
    saved = laptop.post("/setup/naukri", data={"csrf_token": token, "enabled": "on"})
    assert saved.headers["location"] == "/setup/alerts"
    assert "checked" in laptop.get("/setup/naukri").text


def test_setup_pages_run_only_the_local_health_checks(laptop: TestClient, env: Env) -> None:
    # A mailbox login plus a Claude call made every setup click take ~8 s.
    for path in ["/setup", *(f"/setup/{s.slug}" for s in STEPS)]:
        assert laptop.get(path).status_code == 200, path
    assert env.health.calls
    assert all(live is False for _, live in env.health.calls)


def test_alerts_step_saves_notify_and_sheet(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/alerts")
    response = laptop.post(
        "/setup/alerts",
        data={
            "csrf_token": token,
            "whatsapp_number": "+1 555 0100 123",
            "email_digest": "on",
            "digest_hour": "7",
            "google_sheet_id": "sheet-id-for-tests",
            "sync_enabled": "on",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/setup"
    config = _config(env)
    assert config.notify.whatsapp_number == "+15550100123"
    assert config.notify.digest_hour == 7
    assert config.sheet.sync_enabled
    assert config.sheet.google_sheet_id == "sheet-id-for-tests"


def test_alerts_step_validates_number_and_sheet(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/alerts")
    bad = laptop.post(
        "/setup/alerts",
        data={"csrf_token": token, "whatsapp_number": "12", "sync_enabled": "on"},
    )
    assert bad.status_code == 422
    assert _config(env).notify.whatsapp_number is None


def test_wizard_complete_for_new_member(server_app: FastAPI, env: Env) -> None:
    client = server_client(server_app, "bo.test@example.com")
    assert asyncio.run(env.configs.load("bo")) is None
    assert "Setup is complete" not in client.get("/setup").text
    env.health._member["bo"] = [ConnectorHealth(name="linkedin", ok=True)]  # pyright: ignore[reportPrivateUsage]
    steps: list[tuple[str, dict[str, str]]] = [
        ("roles", {"keywords": "backend engineer"}),
        ("locations", {"cities": "Pune", "countries": "IN"}),
        (
            "profile",
            {
                "contact.full_name": "Bo Test",
                "contact.email": "bo.test@example.com",
                "wa-0-country": "IN",
                "wa-0-status": "authorized",
            },
        ),
        ("claude", {"token": CLAUDE_TOKEN}),
    ]
    token = csrf_of(client, "/setup/resume")
    client.post(
        "/setup/resume",
        data={"csrf_token": token},
        files={"resume": ("bo.md", b"# Bo Test\n- Go\n", "text/markdown")},
    )
    for slug, data in steps:
        token = csrf_of(client, f"/setup/{slug}")
        assert client.post(f"/setup/{slug}", data={"csrf_token": token, **data}).status_code == 303
    assert "Setup is complete" in client.get("/setup").text
    config = asyncio.run(env.configs.load("bo"))
    assert config is not None
    assert config.member_id == "bo"
    assert asyncio.run(env.configs.load("asha")) is not None
    assert env.secrets.peek("vault://bo/claude/token") == CLAUDE_TOKEN
    assert env.secrets.peek("vault://asha/claude/token") is None
    # BF13: the profile step recorded where Bo may work, in Bo's own profile only.
    bo = asyncio.run(env.profiles.latest("bo"))
    assert bo is not None
    assert bo.authorization_for("IN") is not None
    assert asyncio.run(env.profiles.latest("asha")) is None


def test_oversized_request_is_refused_before_parsing(laptop: TestClient, env: Env) -> None:
    response = laptop.post(
        "/setup/resume",
        content=b"x",
        headers={"Content-Length": str(50 * 1024 * 1024), "Content-Type": "multipart/form-data"},
    )
    assert response.status_code == 413
    assert "content-security-policy" in response.headers
    assert env.resumes.imports == []


# ---------------------------------------------------------------- past applications (ON10)

HISTORY_CSV = (
    "Company,Job Title,Date Applied,Status\n"
    "Acme Careers Testbed,Backend Engineer II,2026-10-01,Applied\n"
    "Globex Labs,Python Developer,15/09/2026,Rejected\n"
    "Initech Software,Software Engineer,,Interview\n"
    "Hooli Cloud,Platform Engineer,yesterday-ish,Applied\n"
)


def _imported(env: Env, member_id: str = "asha") -> list[Opportunity]:
    opps = asyncio.run(env.store.list_for_member(member_id, limit=500))
    return [
        o for o in opps if any(r.source is SourceKind.PRIOR_HISTORY for r in o.posting.source_refs)
    ]


def _upload_history(
    laptop: TestClient, content: bytes, name: str = "history.csv"
) -> tuple[int, str, str | None]:
    """POST a history file; returns (status, page text, redirect location)."""
    token = csrf_of(laptop, "/setup/history")
    response = laptop.post(
        "/setup/history",
        data={"csrf_token": token},
        files={"history": (name, content, "text/csv")},
    )
    return response.status_code, response.text, response.headers.get("location")


def test_history_step_imports_a_csv_into_the_store(laptop: TestClient, env: Env) -> None:
    assert 'class="todo"><a href="/setup/history"' in laptop.get("/setup").text
    status, _, location = _upload_history(laptop, HISTORY_CSV.encode())
    assert status == 303
    assert location == "/setup/claude"
    imported = {o.posting.company: o for o in _imported(env)}
    assert set(imported) == {"Acme Careers Testbed", "Globex Labs", "Initech Software"}
    assert imported["Acme Careers Testbed"].state is LifecycleState.SUBMITTED
    assert imported["Acme Careers Testbed"].posting.extras[PRIOR_APPLIED_AT] == "2026-10-01"
    assert imported["Globex Labs"].state is LifecycleState.REJECTED
    assert _imported(env, "bo") == []
    event = next(e for e in env.audit.events if e.action == "console.history.import")
    counts = {k: event.details[k] for k in ("created", "merged", "unchanged", "skipped")}
    assert counts == {"created": 3, "merged": 0, "unchanged": 0, "skipped": 1}
    assert "Acme" not in str(event.model_dump())  # counts only, never the list itself
    assert 'class="done"><a href="/setup/history"' in laptop.get("/setup").text


def test_history_reimport_changes_nothing(laptop: TestClient, env: Env) -> None:
    _upload_history(laptop, HISTORY_CSV.encode())
    before = {o.id: o.state for o in _imported(env)}
    status, _, _ = _upload_history(laptop, HISTORY_CSV.encode())
    assert status == 303
    assert {o.id: o.state for o in _imported(env)} == before
    events = [e for e in env.audit.events if e.action == "console.history.import"]
    assert events[-1].details["unchanged"] == 3
    assert events[-1].details["created"] == 0


def test_history_step_accepts_a_pasted_list(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/history")
    pasted = "Acme Careers Testbed - Backend Engineer II (2026-10-01)\nSRE at Initech Software\n"
    response = laptop.post("/setup/history", data={"csrf_token": token, "pasted": pasted})
    assert response.status_code == 303
    assert {o.posting.company for o in _imported(env)} == {
        "Acme Careers Testbed",
        "Initech Software",
    }


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("history.exe", b"MZ", "CSV export or a text file"),
        ("history.csv", b"\xff\xfe\x00bad", "not UTF-8"),
        ("history.csv", b"Name,Colour\nAsha,blue\n", "needs a company column"),
    ],
)
def test_history_step_rejects_bad_input(
    laptop: TestClient, env: Env, name: str, content: bytes, message: str
) -> None:
    status, text, _ = _upload_history(laptop, content, name)
    assert status == 422
    assert message in text
    assert _imported(env) == []


def test_history_step_needs_input_and_csrf(laptop: TestClient, env: Env) -> None:
    token = csrf_of(laptop, "/setup/history")
    empty = laptop.post("/setup/history", data={"csrf_token": token})
    assert empty.status_code == 422
    assert "paste your past applications" in empty.text
    forged = laptop.post("/setup/history", data={"pasted": "Acme - Backend Engineer"})
    assert forged.status_code == 403
    assert _imported(env) == []
