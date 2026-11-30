"""The Claude Code plugin, the shared skills, the published docs and the status matrix
(TM8, IN1, IN3, X7, OS4, L1, SEC2, ADR-0011, BUILD_BRIEF privacy rule)."""

from __future__ import annotations

import json
import re
import shlex
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast

import pytest
import typer
import yaml
from typer.core import TyperGroup
from typer.testing import CliRunner

import snoozehire
from snoozehire.cli import get_app
from snoozehire.contracts.adapters import AdapterHealth, AdapterHealthStatus
from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.tools import ToolName
from snoozehire.profile.cli import app as profile_app
from snoozehire.profile.editing import AuthStatus
from snoozehire.server.cli import app as server_app
from snoozehire.server.disclaimer import DISCLAIMER
from snoozehire.server.skills import (
    SKILL_NAME,
    SKILLS_ENV,
    UNKNOWN_PLAYBOOK,
    list_skills,
    parse_frontmatter,
    playbook_for,
    skills_root,
)
from snoozehire.server.status_matrix import KNOWN_ADAPTERS, load_health, render_status_matrix
from tests.deploy.helpers import REPO_ROOT

PLUGIN = REPO_ROOT / "plugin"
SKILLS = REPO_ROOT / "skills"
type Json = dict[str, object]


def _json(path: Path) -> Json:
    return cast("Json", json.loads(path.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- plugin


def test_plugin_manifest() -> None:
    manifest = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    assert manifest["name"] == "snoozehire"
    assert manifest["license"] == "Apache-2.0"
    if not snoozehire.__version__.startswith("0.0.0"):  # an installed package
        release = re.sub(r"(\.dev\d+|[-+].*)$", "", snoozehire.__version__)
        assert manifest["version"] == release


def test_mcp_json_runs_the_installed_read_only_stdio_server() -> None:
    """ADR-0011: ``.mcp.json`` runs the installed ``snoozehire mcp serve``. Nothing is
    resolved from a package index at session start (no ``uvx``/``npx``/``pipx``), and the
    argv is a real stdio server command, not a bare command group. The stdio handshake
    itself is exercised in ``tests/spine/test_conductor_mcp.py``."""
    servers = cast("dict[str, Json]", _json(PLUGIN / ".mcp.json")["mcpServers"])
    assert servers == {"snoozehire": {"command": "snoozehire", "args": ["mcp", "serve"]}}
    root = typer.main.get_command(get_app())
    assert isinstance(root, TyperGroup)
    group = root.commands["mcp"]
    assert isinstance(group, TyperGroup)
    serve = group.commands["serve"]
    assert not isinstance(serve, TyperGroup)  # a runnable command, not "Missing command"
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert "uvx" not in readme
    assert "snoozehire mcp serve" in readme


def test_marketplace_points_at_the_plugin() -> None:
    market = _json(REPO_ROOT / ".claude-plugin" / "marketplace.json")
    plugins = cast("list[Json]", market["plugins"])
    assert [p["name"] for p in plugins] == ["snoozehire"]
    source = REPO_ROOT / str(plugins[0]["source"])
    assert source.resolve() == PLUGIN.resolve()
    assert (source / ".claude-plugin" / "plugin.json").is_file()


def test_hook_command_is_a_real_cli_command(tmp_path: Path) -> None:
    hooks = cast("dict[str, list[Json]]", _json(PLUGIN / "hooks" / "hooks.json")["hooks"])
    [entry] = hooks["PreToolUse"]
    assert set(str(entry["matcher"]).split("|")) >= {"Bash", "Read", "Edit", "Write"}
    [hook] = cast("list[Json]", entry["hooks"])
    argv = shlex.split(str(hook["command"]))
    assert argv[:2] == ["snoozehire", "server"]
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "claude --dangerously-skip-permissions"},
    }
    result = CliRunner().invoke(
        server_app, argv[2:], input=json.dumps(payload), env={"SNOOZEHIRE_DATA_DIR": str(tmp_path)}
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def _commands() -> list[Path]:
    return sorted((PLUGIN / "commands").glob("*.md"))


_ALLOWED = re.compile(r"^Bash\(snoozehire(?: --version| [a-z][a-z-]*(?: [a-z][a-z-]*)*(?::\*)?)\)$")


def test_commands_have_front_matter_and_only_scoped_snoozehire_permissions() -> None:
    names = {p.stem for p in _commands()}
    assert {
        "setup",
        "status",
        "run",
        "pause",
        "resume",
        "stop",
        "parked",
        "export",
        "doctor",
    } <= names
    for path in _commands():
        text = path.read_text(encoding="utf-8")
        meta = parse_frontmatter(text)
        assert meta.get("description"), path.name
        tools = [t.strip() for t in meta.get("allowed-tools", "").split(", ") if t.strip()]
        assert tools, path.name
        for tool in tools:
            assert _ALLOWED.fullmatch(tool), f"{path.name}: {tool}"
        assert "dangerously" not in text
        assert "conductor" in text


def test_every_permitted_command_is_a_real_cli_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each ``Bash(snoozehire ...)`` a command may run resolves to a runnable command, so
    ``/snoozehire:doctor`` (ON7) and the rest never point at a missing one."""
    monkeypatch.setenv("SNOOZEHIRE_STRICT_CLI", "1")
    root = typer.main.get_command(get_app())
    assert isinstance(root, TyperGroup)
    for path in _commands():
        tools = parse_frontmatter(path.read_text(encoding="utf-8")).get("allowed-tools", "")
        for tool in (t.strip() for t in tools.split(", ") if t.strip()):
            words = tool.removeprefix("Bash(snoozehire").removesuffix(")").removesuffix(":*")
            words = words.split()
            if words == ["--version"]:
                continue
            command: object = root
            for word in words:
                assert isinstance(command, TyperGroup), f"{path.name}: {tool}"
                assert word in command.commands, f"{path.name}: {tool}"
                command = command.commands[word]
            assert not isinstance(command, TyperGroup), f"{path.name}: {tool} is a group"
    doctor = parse_frontmatter((PLUGIN / "commands" / "doctor.md").read_text(encoding="utf-8"))
    assert "Bash(snoozehire doctor:*)" in doctor["allowed-tools"]


def test_pause_and_resume_pass_a_module() -> None:
    """``snoozehire policy pause|resume`` need a module argument (``all`` for every one)."""
    for name in ("pause", "resume"):
        text = (PLUGIN / "commands" / f"{name}.md").read_text(encoding="utf-8")
        assert "`all`" in text
        assert f"snoozehire policy {name} <module>" in text


def test_setup_previews_before_saving_the_fact_bank() -> None:
    text = (PLUGIN / "commands" / "setup.md").read_text(encoding="utf-8")
    preview, save = text.index('profile import "$ARGUMENTS"`'), text.index("--save")
    assert preview < text.index("confirm") < save


def test_setup_stores_work_authorization_in_the_profile() -> None:
    """ON1, ON4, BF13: what the guided setup asks for is stored with the CLI's own
    options, so a member set up from Claude Code is not skipped everywhere."""
    text = (PLUGIN / "commands" / "setup.md").read_text(encoding="utf-8")
    tools = parse_frontmatter(text)["allowed-tools"]
    assert "Bash(snoozehire profile edit:*)" in tools
    assert "Bash(snoozehire profile show:*)" in tools
    listed = text[text.index("STATUS:") : text.index("--notice-days")]
    assert set(re.findall(r"`([a-z_]+)`", listed)) == {s.value for s in AuthStatus}
    usage = CliRunner().invoke(profile_app, ["edit", "--help"], terminal_width=200).output
    for option in ("--name", "--email", "--work-auth", "--notice-days", "--expected-pay"):
        assert option in text, option
        assert option in usage, option
    assert "--no-relocate" in text
    assert "--no-relocate" in usage


def test_conductor_skill_carries_the_rules_and_the_notice() -> None:
    text = (PLUGIN / "skills" / "conductor" / "SKILL.md").read_text(encoding="utf-8")
    assert parse_frontmatter(text)["name"] == "conductor"
    for phrase in (
        "Never submit an application",
        "Never read or print secrets",
        "Never invent facts",
        "Never bypass permissions",
        "LinkedIn prohibits",
        "/snoozehire:stop",
    ):
        assert phrase in text


# --------------------------------------------------------------------------- skills


def test_every_skill_is_well_formed() -> None:
    skills = list_skills(SKILLS)
    assert len(skills) >= 15
    for skill in skills:
        assert skill.name == skill.path.name
        assert SKILL_NAME.fullmatch(skill.name)
        assert 20 <= len(skill.description) <= 1024, skill.name


def test_every_tier1_adapter_has_its_own_playbook() -> None:
    for _, portal in KNOWN_ADAPTERS:
        assert playbook_for(portal, SKILLS) == f"playbook-{portal.value}"
    assert playbook_for(PortalKind.ICIMS, SKILLS) == UNKNOWN_PLAYBOOK
    assert playbook_for(PortalKind.UNKNOWN, SKILLS) == UNKNOWN_PLAYBOOK


def test_playbooks_use_only_engine_tools() -> None:
    tools = {t.value for t in ToolName}
    for path in sorted(SKILLS.glob("playbook-*/SKILL.md")):
        text = path.read_text(encoding="utf-8")
        assert "submit_application" in text, path.parent.name
        assert "park_job" in text, path.parent.name
        for banned in ("evaluate(", "execute_script", "document.query", "page.evaluate", "xdotool"):
            assert banned not in text, f"{path.parent.name}: {banned}"
        for name in re.findall(r"`([a-z]+_[a-z_]+)`", text):
            if name.startswith(("fill_", "submit_", "lookup_", "park_", "send_", "get_")):
                assert name in tools, f"{path.parent.name}: {name}"


def test_skills_root_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert skills_root({SKILLS_ENV: str(tmp_path)}) == tmp_path
    assert skills_root({SKILLS_ENV: str(tmp_path / "missing")}) is None
    found = skills_root({})
    assert found is not None
    assert found.resolve() == SKILLS.resolve()
    assert playbook_for(PortalKind.LEVER, tmp_path) is None
    monkeypatch.setenv(SKILLS_ENV, str(tmp_path / "missing"))
    assert playbook_for(PortalKind.LEVER) is None


def test_front_matter_parsing() -> None:
    assert parse_frontmatter("---\nname: x\ndescription: y\n---\nbody") == {
        "name": "x",
        "description": "y",
    }
    assert parse_frontmatter("no front matter") == {}
    assert parse_frontmatter("---\n- a list\n---\n") == {}


# --------------------------------------------------------------------------- privacy


_PUBLISHED = [
    *SKILLS.rglob("*.md"),
    *PLUGIN.rglob("*.md"),
    *PLUGIN.rglob("*.json"),
    *(REPO_ROOT / "docs" / "user").glob("*.md"),
    *(REPO_ROOT / "docs" / "security").glob("*.md"),
    *(REPO_ROOT / "deploy").rglob("*.*"),
    *(REPO_ROOT / "worker").rglob("*.*"),
    REPO_ROOT / ".claude-plugin" / "marketplace.json",
]
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\w.:/-])\+?\d[\d ()-]{8,}\d(?![\w.:/-])")
_MONEY = re.compile(r"(₹|\$|£|€)\s?\d|\b\d+(\.\d+)?\s?(LPA|lpa)\b|\bCTC\b[^\n]{0,20}\d")


@pytest.mark.parametrize("path", _PUBLISHED, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_published_files_hold_no_personal_data(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for match in _EMAIL.finditer(text):
        domain = match.group(0).split("@", 1)[1].lower()
        assert domain in {"example.com", "example.org", "example.net"}, match.group(0)
    for match in _PHONE.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        assert len(digits) < 10, f"phone-like number {match.group(0)!r}"
    assert not _MONEY.search(text), "salary-like figure"


def test_threat_model_covers_the_sec2_threats() -> None:
    """SEC2: hostile pages, emails and posts, malicious adapters, a stolen laptop."""
    text = (REPO_ROOT / "docs" / "security" / "threat-model.md").read_text(encoding="utf-8")
    headings = [line.lower() for line in text.splitlines() if line.startswith("### ")]
    for threat in (
        "hostile web pages",
        "hostile emails",
        "hostile hiring posts",
        "malicious contributed adapters",
        "stolen or shared laptop",
    ):
        assert any(threat in h for h in headings), threat


def test_threat_model_cites_tests_that_exist() -> None:
    text = (REPO_ROOT / "docs" / "security" / "threat-model.md").read_text(encoding="utf-8")
    deploy_tests = REPO_ROOT / "engine" / "tests" / "deploy"
    for name in sorted(set(re.findall(r"`(?:engine/tests/deploy/)?(test_[a-z_]+\.py)`", text))):
        assert (deploy_tests / name).is_file(), name


def test_user_docs_exist() -> None:
    """OS4: quickstart, configuration reference, adapter guide, status matrix, safety."""
    docs = REPO_ROOT / "docs" / "user"
    for name in ("quickstart", "configuration", "adapter-guide", "portal-status", "safety"):
        assert (docs / f"{name}.md").is_file(), name


def test_readme_links_the_user_docs_and_states_the_real_status() -> None:
    """OS4: the public README points at the user docs, and every relative link in it
    resolves; its status line no longer says there is no code."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "no code yet" not in readme.lower()
    links = set(re.findall(r"\]\(([^)#]+)\)", readme))
    for name in ("quickstart", "configuration", "safety", "server"):
        assert f"docs/user/{name}.md" in links, name
    for link in links:
        if "://" not in link:
            assert (REPO_ROOT / link).exists(), link


# --------------------------------------------------------------------------- L1 and X7


def test_disclaimer_says_what_l1_requires() -> None:
    lowered = DISCLAIMER.lower()
    assert "linkedin" in lowered
    assert "prohibit" in lowered
    assert "terms" in lowered
    assert "responsible" in lowered


def test_status_matrix_from_health_records(tmp_path: Path) -> None:
    verified = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    healths = [
        AdapterHealth(
            adapter="greenhouse", status=AdapterHealthStatus.WORKING, last_verified_at=verified
        ),
        AdapterHealth(adapter="workday", status=AdapterHealthStatus.BROKEN, consecutive_failures=4),
        AdapterHealth(adapter="community_portal", status=AdapterHealthStatus.DEGRADED),
    ]
    source = tmp_path / "health.json"
    source.write_text(json.dumps([h.model_dump(mode="json") for h in healths]), encoding="utf-8")
    text = render_status_matrix(load_health(source), generated=date(2026, 11, 29))
    rows = {
        line.split("|")[1].strip(" `"): line for line in text.splitlines() if line.startswith("| `")
    }
    assert list(rows) == [name for name, _ in KNOWN_ADAPTERS] + ["community_portal"]
    assert "| working | 2026-11-20 | 0 |" in rows["greenhouse"]
    assert "| broken | never | 4 |" in rows["workday"]
    assert "| untested | never | 0 |" in rows["lever"]
    assert "| other | degraded |" in rows["community_portal"]
    assert "_Generated 2026-11-29._" in text


def test_status_matrix_cli(tmp_path: Path) -> None:
    out = tmp_path / "portal-status.md"
    result = CliRunner().invoke(server_app, ["status-matrix", "--output", str(out)])
    assert result.exit_code == 0
    assert out.read_text(encoding="utf-8") == render_status_matrix([])
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"adapter": "x", "status": "fine"}]), encoding="utf-8")
    assert CliRunner().invoke(server_app, ["status-matrix", "--health", str(bad)]).exit_code != 0


def test_compose_example_header_names_the_generator() -> None:
    text = (REPO_ROOT / "deploy" / "compose.example.yaml").read_text(encoding="utf-8")
    assert text.startswith("# Generated by `snoozehire server`")
    assert isinstance(yaml.safe_load(text), dict)
