"""Generated compose files: isolation, hardening and the committed examples (TM1, TM2,
TM9, SEC1, ADR-0007, ADR-0011)."""

from __future__ import annotations

import json
import os
from itertools import combinations
from pathlib import Path
from typing import cast

import pytest
import yaml

from snoozehire.browser.settings import live_from_env
from snoozehire.console.wiring import TRUSTED_PROXIES_ENV, make_settings
from snoozehire.contracts.config import MemberRole, RunMode, ServerConfig
from snoozehire.server.compose import (
    ENGINE_SERVICE,
    build_compose,
    build_workers,
    member_network,
    render_compose_yaml,
    render_env,
    render_server_config,
    render_workers_json,
    worker_service,
)
from snoozehire.server.state import ImageSet
from snoozehire.server.status_matrix import render_status_matrix
from snoozehire.server.workers import load_workers
from tests.deploy.helpers import REPO_ROOT, example_state

type Doc = dict[str, object]


def _services() -> dict[str, Doc]:
    return cast("dict[str, Doc]", build_compose(example_state())["services"])


def _networks_of(service: Doc) -> set[str]:
    return set(cast("dict[str, object]", service["networks"]))


def _mounts(service: Doc) -> list[dict[str, object]]:
    return cast("list[dict[str, object]]", service["volumes"])


def _workers() -> dict[str, Doc]:
    return {name: s for name, s in _services().items() if name.startswith("worker-")}


def test_one_worker_per_active_member() -> None:
    assert set(_services()) == {ENGINE_SERVICE, "worker-asha", "worker-ops"}
    state = example_state()
    state.members[1].active = False
    services = cast("dict[str, object]", build_compose(state)["services"])
    assert "worker-ops" not in services


def test_no_docker_socket_anywhere() -> None:
    text = render_compose_yaml(example_state())
    assert "docker.sock" not in text
    assert "/var/run/docker" not in text
    assert "privileged" not in text


def test_workers_never_share_a_network() -> None:
    workers = _workers()
    for (_, a), (_, b) in combinations(workers.items(), 2):
        assert _networks_of(a).isdisjoint(_networks_of(b))


def test_member_network_is_internal_and_only_engine_plus_worker() -> None:
    doc = build_compose(example_state())
    networks = cast("dict[str, Doc]", doc["networks"])
    services = _services()
    for member in ("asha", "ops"):
        net = member_network(member)
        assert networks[net]["internal"] is True
        on_it = {name for name, s in services.items() if net in _networks_of(s)}
        assert on_it == {ENGINE_SERVICE, worker_service(member)}
    assert "internal" not in networks["edge"]
    egress = networks["egress-asha"]
    assert cast("dict[str, str]", egress["driver_opts"]) == {
        "com.docker.network.bridge.enable_icc": "false"
    }


def test_worker_mounts_only_its_own_files() -> None:
    for name, service in _workers().items():
        member = name.removeprefix("worker-")
        sources = {str(m["source"]) for m in _mounts(service)}
        assert sources == {
            f"./workers/{member}",
            f"./runs/{member}",
            f"./secrets/workers/{member}.token",
            f"./secrets/workers/{member}.vnc",
        }
        for mount in _mounts(service):
            if "secrets" in str(mount["source"]):
                assert mount.get("read_only") is True


def test_runs_directory_has_the_same_path_in_engine_and_worker() -> None:
    services = _services()
    engine_runs = next(m for m in _mounts(services[ENGINE_SERVICE]) if m["source"] == "./runs")
    for name, service in _workers().items():
        member = name.removeprefix("worker-")
        runs = next(m for m in _mounts(service) if m["source"] == f"./runs/{member}")
        assert runs["target"] == f"{engine_runs['target']}/{member}"
        env = cast("dict[str, str]", service["environment"])
        assert env["SNOOZEHIRE_RUNS_DIR"] == runs["target"]


def test_the_installed_engine_may_reach_real_sites() -> None:
    env = cast("dict[str, str]", _services()[ENGINE_SERVICE]["environment"])
    assert live_from_env(env) is True


def test_only_the_console_and_webhook_are_published_and_only_on_loopback() -> None:
    for name, service in _services().items():
        if name != ENGINE_SERVICE:
            assert "ports" not in service
    engine = _services()[ENGINE_SERVICE]
    ports = cast("list[dict[str, object]]", engine["ports"])
    assert [p["target"] for p in ports] == [8765, 8767]  # console, WhatsApp webhook
    assert all(p["host_ip"] == "127.0.0.1" for p in ports)
    command = cast("list[str]", engine["command"])
    assert command[command.index("--webhook-port") + 1] == "8767"


def test_hardening_on_every_service() -> None:
    for service in _services().values():
        assert service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in cast("list[str]", service["security_opt"])
        assert str(service["user"]).startswith("${SNOOZEHIRE_UID")
    engine = _services()[ENGINE_SERVICE]
    assert engine["read_only"] is True
    secrets_mount = next(m for m in _mounts(engine) if m["source"] == "./secrets/workers")
    assert secrets_mount["read_only"] is True


def test_console_binds_to_the_edge_address_and_trusts_only_its_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _services()[ENGINE_SERVICE]
    command = cast("list[str]", engine["command"])
    assert command[:4] == ["snoozehire", "console", "serve", "--server"]
    assert command[command.index("--host") + 1] == "10.89.0.2"
    env = cast("dict[str, str]", engine["environment"])
    assert env["SNOOZEHIRE_CONSOLE_TRUSTED_PROXIES"] == "10.89.0.1"
    # Found live: compose set it but the console never read it, so every member got 403.
    monkeypatch.setenv(TRUSTED_PROXIES_ENV, env[TRUSTED_PROXIES_ENV])
    settings = make_settings(tmp_path, mode=RunMode.SERVER)
    assert settings.trusted_proxies == ("10.89.0.1",)
    template = command[command.index("--novnc-url") + 1]
    assert template.startswith("https://snoozehire-box.example-tailnet.ts.net/")
    assert "{member_id}" in template


def test_mcp_allowed_hosts_match_the_engine_member_addresses() -> None:
    env = cast("dict[str, str]", _services()[ENGINE_SERVICE]["environment"])
    assert env["SNOOZEHIRE_MCP_ALLOWED_HOSTS"] == "10.89.1.2:8766,10.89.2.2:8766"


def test_workers_file_matches_compose() -> None:
    services = _services()
    workers = cast("list[dict[str, str]]", build_workers(example_state())["workers"])
    for entry in workers:
        service = services[entry["service"]]
        net = cast("dict[str, dict[str, str]]", service["networks"])
        assert net[member_network(entry["member_id"])]["ipv4_address"] == entry["ip"]
        assert entry["supervisor_url"] == f"http://{entry['ip']}:7070"
        assert entry["cdp_url"].startswith(f"http://{entry['ip']}:")
        assert entry["token_file"].startswith("/run/secrets/workers/")
    assert workers[0]["mcp_url"] == "http://10.89.1.2:8766/mcp"


def test_load_workers_reads_the_generated_file(tmp_path: Path) -> None:
    path = tmp_path / "workers.json"
    path.write_text(render_workers_json(example_state()), encoding="utf-8")
    endpoints = load_workers(path)
    assert set(endpoints) == {"asha", "ops"}
    assert endpoints["asha"].ip == "10.89.1.10"


def test_compose_yaml_round_trips() -> None:
    text = render_compose_yaml(example_state())
    assert text.startswith("# Generated by `snoozehire server`")
    assert yaml.safe_load(text) == json.loads(json.dumps(build_compose(example_state())))


def test_env_file_has_no_secrets_and_refuses_unsafe_values() -> None:
    text = render_env(example_state())
    assert "SNOOZEHIRE_ENGINE_IMAGE=ghcr.io/ayush-devv/snoozehire-engine:0.1.0" in text
    for word in ("TOKEN", "PASSWORD", "SECRET", "KEY="):
        assert word not in text.upper().replace("NO SECRETS", "")
    state = example_state()
    state.images = ImageSet(engine="evil image\nX=1", worker="w")
    with pytest.raises(ValueError, match="unsafe"):
        render_env(state)


def test_server_config_is_the_contract_model() -> None:
    data = yaml.safe_load(render_server_config(example_state()))
    config = ServerConfig.model_validate(data)
    assert [m.id for m in config.members] == ["asha", "ops"]
    assert config.members[1].role is MemberRole.ADMIN
    assert config.server_concurrency == 3


# --------------------------------------------------------------------------- examples

_EXAMPLES = {
    "deploy/compose.example.yaml": lambda: render_compose_yaml(example_state()),
    "deploy/example.env": lambda: render_env(example_state()),
    "deploy/workers.example.json": lambda: render_workers_json(example_state()),
    # X7: every adapter stays "untested" until it is verified on a real portal.
    "docs/user/portal-status.md": lambda: render_status_matrix([]),
}


@pytest.mark.parametrize("relative", sorted(_EXAMPLES))
def test_committed_examples_match_the_generator(relative: str) -> None:
    path = REPO_ROOT / relative
    expected = _EXAMPLES[relative]()
    if os.environ.get("SNOOZEHIRE_REGEN_EXAMPLES") == "1":
        path.write_text(expected, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == expected, (
        f"{relative} is stale: run SNOOZEHIRE_REGEN_EXAMPLES=1 uv run pytest "
        "engine/tests/deploy/test_compose.py"
    )
