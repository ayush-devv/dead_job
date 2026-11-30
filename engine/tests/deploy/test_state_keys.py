"""Deploy state, install layout and key files (TM2, SEC1, ADR-0002, ADR-0007)."""

from __future__ import annotations

import base64
import hashlib
import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.server.keys import (
    create_key_file,
    create_text_secret,
    key_fingerprint,
    load_key_file,
    new_supervisor_token,
    new_vnc_password,
    read_text_secret,
)
from snoozehire.server.state import (
    ImageSet,
    MemberRecord,
    Ports,
    ServerLayout,
    ServerState,
    timestamp,
    validate_member_id,
)
from tests.deploy.helpers import NOW, example_state

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


@pytest.mark.parametrize("member_id", ["a", "asha", "dev-2", "x1", "a" * 32])
def test_valid_member_ids(member_id: str) -> None:
    assert validate_member_id(member_id) == member_id


@pytest.mark.parametrize(
    "member_id", ["", "Asha", "2dev", "dev-", "-dev", "a--b", "a_b", "a.b", "a:b", "a" * 33, "a b"]
)
def test_invalid_member_ids(member_id: str) -> None:
    with pytest.raises(ValueError, match="invalid member id"):
        validate_member_id(member_id)


def test_layout_refuses_spaces(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="spaces"):
        ServerLayout(tmp_path / "my server")


def test_layout_paths(tmp_path: Path) -> None:
    layout = ServerLayout(tmp_path)
    assert layout.kek_file == tmp_path / "data" / "keys" / "kek.key"
    assert layout.supervisor_token_file("asha") == tmp_path / "secrets" / "workers" / "asha.token"
    assert layout.member_runs_dir("asha") == tmp_path / "runs" / "asha"
    assert layout.member_config_file("asha") == tmp_path / "data/members/asha/config.yaml"
    assert not layout.exists()
    with pytest.raises(FileNotFoundError, match="snoozehire server install"):
        layout.load_state()


def test_state_round_trip(tmp_path: Path) -> None:
    layout = ServerLayout(tmp_path)
    state = example_state()
    layout.save_state(state)
    assert layout.load_state() == state


def test_state_subnets() -> None:
    state = example_state()
    assert str(state.subnet(0)) == "10.89.0.0/24"
    assert str(state.subnet(2)) == "10.89.2.0/24"
    assert state.host_ip(1, 10) == "10.89.1.10"


def test_state_rejects_duplicate_members() -> None:
    state = example_state()
    asha = state.members[0]
    with pytest.raises(ValidationError, match="unique"):
        ServerState(images=state.images, members=[asha, asha], next_index=3)
    twin = asha.model_copy(update={"id": "asha-2"})
    with pytest.raises(ValidationError, match="indexes must be unique"):
        ServerState(images=state.images, members=[asha, twin], next_index=3)
    with pytest.raises(ValidationError, match="next_index"):
        ServerState(images=state.images, members=[asha], next_index=1)


@pytest.mark.parametrize("base", ["10.89.0.0/24", "10.89.1.0/16", "fd00::/16", "nonsense"])
def test_state_rejects_bad_network_base(base: str) -> None:
    with pytest.raises(ValidationError):
        ServerState(images=example_state().images, network_base=base)


def test_member_record_validates_id() -> None:
    with pytest.raises(ValidationError, match="invalid member id"):
        MemberRecord(id="Bad_ID", display_name="x", index=1)


def test_funnel_port_must_differ_from_console() -> None:
    with pytest.raises(ValidationError, match="Funnel"):
        Ports(console_https=443, webhook_https=443)


@pytest.mark.parametrize(
    "ports", [{"webhook": 8765}, {"webhook_host": 8765}], ids=["engine", "host"]
)
def test_webhook_port_must_differ_from_console(ports: dict[str, int]) -> None:
    """ADR-0008: Funnel points at the webhook's own app, never at the console."""
    with pytest.raises(ValidationError, match="webhook port must differ"):
        Ports.model_validate(ports)


def test_image_set_pinned() -> None:
    assert not ImageSet(engine="r/e:1", worker="r/w:1").pinned
    digest = "sha256:" + "0" * 64
    assert ImageSet(engine=f"r/e@{digest}", worker=f"r/w@{digest}").pinned


def test_timestamp_is_utc() -> None:
    assert timestamp(NOW) == "20261129T230000Z"


# --------------------------------------------------------------------------- keys


def test_key_file_format_matches_the_vault(tmp_path: Path) -> None:
    path = tmp_path / "keys" / "kek.key"
    fingerprint = create_key_file(path)
    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    key = base64.b64decode(raw.strip(), validate=True)
    assert len(key) == 32
    assert load_key_file(path) == key
    expected = hashlib.sha256(b"snoozehire-kek-id\x00" + key).hexdigest()[:16]
    assert fingerprint == expected == key_fingerprint(key)


@posix_only
def test_key_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "keys" / "kek.key"
    create_key_file(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_key_file_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "kek.key"
    create_key_file(path)
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        create_key_file(path)
    assert path.read_bytes() == before


@posix_only
def test_load_refuses_a_readable_key(tmp_path: Path) -> None:
    path = tmp_path / "kek.key"
    create_key_file(path)
    path.chmod(0o644)
    with pytest.raises(SecretUnavailable, match="chmod 600"):
        load_key_file(path)


def test_load_rejects_garbage(tmp_path: Path) -> None:
    path = tmp_path / "bad.key"
    path.write_bytes(b"not base64!!\n")
    if os.name != "nt":
        path.chmod(0o600)
    with pytest.raises(SecretUnavailable, match="not a valid"):
        load_key_file(path)
    short = tmp_path / "short.key"
    short.write_bytes(base64.b64encode(b"x" * 8) + b"\n")
    if os.name != "nt":
        short.chmod(0o600)
    with pytest.raises(SecretUnavailable, match="32-byte"):
        load_key_file(short)
    with pytest.raises(SecretUnavailable, match="not found"):
        load_key_file(tmp_path / "missing.key")


def test_text_secrets(tmp_path: Path) -> None:
    token = new_supervisor_token()
    assert len(token) >= 40
    path = create_text_secret(tmp_path / "w" / "asha.token", token)
    assert read_text_secret(path) == token
    with pytest.raises(FileExistsError):
        create_text_secret(path, "other")
    create_text_secret(path, "replaced", overwrite=True)
    assert read_text_secret(path) == "replaced"
    with pytest.raises(ValueError, match="single non-empty line"):
        create_text_secret(tmp_path / "x", "two\nlines")
    with pytest.raises(SecretUnavailable, match="not found"):
        read_text_secret(tmp_path / "missing")


def test_vnc_password_shape() -> None:
    password = new_vnc_password()
    assert len(password) == 8
    assert password.isalnum()
    assert new_vnc_password() != password or new_vnc_password() != password
