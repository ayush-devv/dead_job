"""The team server's install layout and persisted deploy state (TM1, TM2, TM9, ADR-0011).

Everything lives under one install directory (no spaces in paths, ADR-0002)::

    <root>/
      compose.yaml        generated: engine + one static worker service per member
      .env                generated: image references, uid/gid, ports (no secrets)
      server.json         deploy state: members, network plan, image history
      workers.json        generated: how the engine reaches each worker (no secrets)
      data/               the engine's data dir (/data): database, members' configs and
                          evidence, server.yaml, keys/kek.key
      secrets/            backup.key and workers/<member>.{token,vnc} (0700)
      workers/<member>/   that member's worker home: browser profile, Claude config
      runs/<member>/      per-run directories, mounted at the same path in the engine
                          and in that member's worker only
      backups/            encrypted backup archives

Member IDs on the server are DNS-label-like (``asha``, ``dev-2``) because they name
compose services, networks and directories.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import MemberRole

__all__ = [
    "MEMBER_ID_PATTERN",
    "SERVER_STATE_VERSION",
    "ImageSet",
    "MemberRecord",
    "Ports",
    "ServerLayout",
    "ServerState",
    "atomic_write",
    "timestamp",
    "validate_member_id",
]

SERVER_STATE_VERSION = 1
MEMBER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,30}[a-z0-9]$|^[a-z]$")
_MAX_MEMBERS = 250


def validate_member_id(member_id: str) -> str:
    """Return ``member_id`` if it is a valid server member ID, else raise ValueError."""
    if not MEMBER_ID_PATTERN.fullmatch(member_id) or "--" in member_id:
        msg = (
            f"invalid member id {member_id!r}: use 1-32 lowercase letters, digits and "
            "single hyphens, starting with a letter (e.g. 'asha' or 'dev-2')"
        )
        raise ValueError(msg)
    return member_id


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class MemberRecord(_Model):
    """One member as the deploy tooling knows them (no secrets)."""

    id: str
    display_name: str = Field(min_length=1, max_length=100)
    role: MemberRole = MemberRole.MEMBER
    tailscale_login: str | None = Field(default=None, max_length=320)
    index: int = Field(ge=1, le=_MAX_MEMBERS, description="Stable; picks the member subnet.")
    active: bool = True
    added_at: AwareDatetime = Field(default_factory=utc_now)

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        return validate_member_id(value)


class Ports(_Model):
    """Ports used by the stack. Host ports bind to 127.0.0.1 only."""

    console_host: int = Field(default=8765, ge=1024, le=65535)
    console: int = Field(default=8765, ge=1, le=65535)
    mcp: int = Field(default=8766, ge=1, le=65535)
    supervisor: int = Field(default=7070, ge=1, le=65535)
    cdp: int = Field(default=9222, ge=1, le=65535)
    novnc: int = Field(default=6080, ge=1, le=65535)
    console_https: int = Field(default=443, ge=1, le=65535)
    webhook_https: int = Field(default=8443, ge=1, le=65535)
    webhook_host: int = Field(
        default=8767, ge=1024, le=65535, description="Host port of the WhatsApp webhook app."
    )
    webhook: int = Field(
        default=8767, ge=1, le=65535, description="Engine port of the WhatsApp webhook app."
    )

    @model_validator(mode="after")
    def _funnel_port_differs(self) -> Self:
        # Tailscale Funnel is enabled per HTTPS port: sharing the console's port would
        # make the whole console public (ADR-0007 control 7).
        if self.console_https == self.webhook_https:
            msg = "the webhook (Funnel) port must differ from the console's HTTPS port"
            raise ValueError(msg)
        # The webhook is its own app (ADR-0008): on the console's port, Funnel would
        # forward public requests to the console.
        if self.webhook == self.console or self.webhook_host == self.console_host:
            msg = "the WhatsApp webhook port must differ from the console's port"
            raise ValueError(msg)
        return self


DEFAULT_IMAGE_REGISTRY = "ghcr.io/ayush-devv"
_REGISTRY = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d{1,5})?(/[a-z0-9]+([._-][a-z0-9]+)*)*$")


def validate_registry(value: str) -> str:
    """A registry host with an optional port and path, such as ``localhost:5000``."""
    if not _REGISTRY.fullmatch(value) or len(value) > 200:
        msg = f"invalid image registry {value!r} (e.g. ghcr.io/owner or localhost:5000)"
        raise ValueError(msg)
    return value


class ImageSet(_Model):
    """The engine and worker image references (``repo:tag`` or ``repo@sha256:...``)."""

    engine: str = Field(min_length=1)
    worker: str = Field(min_length=1)
    recorded_at: AwareDatetime = Field(default_factory=utc_now)

    @property
    def pinned(self) -> bool:
        """True when both references are pinned by digest."""
        return "@sha256:" in self.engine and "@sha256:" in self.worker


class ServerState(_Model):
    """Persisted in ``server.json``; the single source the generated files come from."""

    version: int = SERVER_STATE_VERSION
    created_at: AwareDatetime = Field(default_factory=utc_now)
    hostname: str | None = Field(
        default=None, description="The server's Tailscale DNS name, e.g. box.tailnet.ts.net."
    )
    uid: int = Field(default=1000, ge=0)
    gid: int = Field(default=1000, ge=0)
    network_base: str = Field(default="10.89.0.0/16")
    ports: Ports = Field(default_factory=Ports)
    server_concurrency: int = Field(default=3, ge=1, le=32)
    webhook_funnel: bool = Field(default=False, description="Expose /webhooks/whatsapp.")
    images: ImageSet
    image_registry: str = Field(
        default=DEFAULT_IMAGE_REGISTRY,
        description="Where install and update pull the images from (see install --registry).",
    )
    image_history: list[ImageSet] = Field(default_factory=list[ImageSet])
    members: list[MemberRecord] = Field(default_factory=list[MemberRecord])
    next_index: int = Field(default=1, ge=1)
    last_backup: str | None = None
    pre_update_backup: str | None = Field(
        default=None,
        description="The archive taken just before the last update: what rollback restores.",
    )
    last_update: AwareDatetime | None = None

    @field_validator("image_registry")
    @classmethod
    def _registry(cls, value: str) -> str:
        return validate_registry(value)

    @field_validator("network_base")
    @classmethod
    def _network(cls, value: str) -> str:
        net = ipaddress.ip_network(value, strict=True)
        if not isinstance(net, ipaddress.IPv4Network) or net.prefixlen != 16:
            msg = "network_base must be an IPv4 /16 such as 10.89.0.0/16"
            raise ValueError(msg)
        return str(net)

    @model_validator(mode="after")
    def _members_consistent(self) -> Self:
        ids = [m.id for m in self.members]
        if len(ids) != len(set(ids)):
            msg = "member ids must be unique"
            raise ValueError(msg)
        indexes = [m.index for m in self.members]
        if len(indexes) != len(set(indexes)):
            msg = "member indexes must be unique"
            raise ValueError(msg)
        if indexes and self.next_index <= max(indexes):
            msg = "next_index must be above every member index"
            raise ValueError(msg)
        return self

    def member(self, member_id: str) -> MemberRecord | None:
        """The member with ``member_id``, or None."""
        return next((m for m in self.members if m.id == member_id), None)

    def subnet(self, index: int) -> ipaddress.IPv4Network:
        """``index`` 0 is the edge network; members use 1..250 (one /24 each)."""
        base = ipaddress.IPv4Network(self.network_base)
        return list(base.subnets(new_prefix=24))[index]

    def host_ip(self, index: int, host: int) -> str:
        """The address ``.host`` in subnet ``index``."""
        return str(self.subnet(index).network_address + host)


class ServerLayout:
    """Paths of one server install. Pure: creating directories is the installer's job."""

    def __init__(self, root: Path) -> None:
        if " " in str(root):
            msg = f"the install path must not contain spaces (ADR-0002): {root}"
            raise ValueError(msg)
        self.root = root

    @property
    def compose_file(self) -> Path:
        """``compose.yaml``."""
        return self.root / "compose.yaml"

    @property
    def env_file(self) -> Path:
        """``.env`` (compose variables, no secrets)."""
        return self.root / ".env"

    @property
    def state_file(self) -> Path:
        """``server.json``."""
        return self.root / "server.json"

    @property
    def workers_file(self) -> Path:
        """``workers.json`` (mounted read-only into the engine)."""
        return self.root / "workers.json"

    @property
    def data_dir(self) -> Path:
        """The engine's ``/data``."""
        return self.root / "data"

    @property
    def kek_file(self) -> Path:
        """The key-encryption key, where the vault expects it (``/data/keys/kek.key``)."""
        return self.data_dir / "keys" / "kek.key"

    @property
    def server_config_file(self) -> Path:
        """``data/server.yaml``: the contract ``ServerConfig`` the engine reads."""
        return self.data_dir / "server.yaml"

    def member_config_file(self, member_id: str) -> Path:
        """``data/members/<id>/config.yaml`` (the vault/config server layout)."""
        return self.data_dir / "members" / member_id / "config.yaml"

    @property
    def secrets_dir(self) -> Path:
        """``secrets/`` (0700): never in backups."""
        return self.root / "secrets"

    @property
    def backup_key_file(self) -> Path:
        """``secrets/backup.key``."""
        return self.secrets_dir / "backup.key"

    @property
    def worker_secrets_dir(self) -> Path:
        """``secrets/workers/`` (mounted read-only into the engine)."""
        return self.secrets_dir / "workers"

    def supervisor_token_file(self, member_id: str) -> Path:
        """``secrets/workers/<id>.token``."""
        return self.worker_secrets_dir / f"{member_id}.token"

    def vnc_password_file(self, member_id: str) -> Path:
        """``secrets/workers/<id>.vnc``."""
        return self.worker_secrets_dir / f"{member_id}.vnc"

    def worker_home(self, member_id: str) -> Path:
        """``workers/<id>/``: browser profile and Claude config of one member."""
        return self.root / "workers" / member_id

    @property
    def runs_dir(self) -> Path:
        """``runs/`` (the engine mounts all of it)."""
        return self.root / "runs"

    def member_runs_dir(self, member_id: str) -> Path:
        """``runs/<id>/`` (that member's worker mounts only this)."""
        return self.runs_dir / member_id

    @property
    def backups_dir(self) -> Path:
        """``backups/``."""
        return self.root / "backups"

    def exists(self) -> bool:
        """True when this directory already holds an install."""
        return self.state_file.is_file()

    def load_state(self) -> ServerState:
        """Read and validate ``server.json``."""
        if not self.state_file.is_file():
            msg = f"no SnoozeHire server install in {self.root} (run: snoozehire server install)"
            raise FileNotFoundError(msg)
        return ServerState.model_validate_json(self.state_file.read_text(encoding="utf-8"))

    def save_state(self, state: ServerState) -> None:
        """Write ``server.json`` atomically."""
        payload = json.dumps(state.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        atomic_write(self.state_file, payload)


def atomic_write(path: Path, text: str, *, mode: int = 0o644) -> None:
    """Write ``text`` to ``path`` via a temporary file and an atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    if os.name != "nt":
        tmp.chmod(mode)
    tmp.replace(path)


def timestamp(moment: datetime) -> str:
    """A file-name-safe UTC timestamp, e.g. ``20261129T230000Z``."""
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
