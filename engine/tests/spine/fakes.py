"""Test doubles for the spine tests (no model, no network beyond loopback)."""

from __future__ import annotations

import json
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from snoozehire.contracts.connectors import SecretRef
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.driver import ProcessResult

__all__ = ["CapturedRun", "MemorySecretStore", "RecordingRunner", "cli_json"]


class MemorySecretStore:
    """A :class:`~snoozehire.contracts.connectors.SecretStore` held in a dict."""

    def __init__(self, values: Mapping[tuple[str, str], str] | None = None) -> None:
        self._values = {k: SecretStr(v) for k, v in (values or {}).items()}

    async def get(self, ref: SecretRef) -> SecretStr:
        try:
            return self._values[(ref.member_id, ref.name)]
        except KeyError:
            raise SecretUnavailable(ref.uri) from None

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        self._values[(ref.member_id, ref.name)] = value

    async def delete(self, ref: SecretRef) -> None:
        self._values.pop((ref.member_id, ref.name), None)

    async def exists(self, ref: SecretRef) -> bool:
        return (ref.member_id, ref.name) in self._values


@dataclass
class CapturedRun:
    """One process launch seen by :class:`RecordingRunner`."""

    argv: list[str]
    env: dict[str, str]
    cwd: Path
    stdin: str
    timeout_s: float
    files: dict[str, str] = field(default_factory=dict[str, str])
    mcp_mode: int | None = None
    skills: list[str] = field(default_factory=list[str])


def cli_json(
    *,
    result: str = "",
    structured: dict[str, Any] | None = None,
    subtype: str = "success",
    is_error: bool = False,
    turns: int = 2,
    input_tokens: int = 1000,
    output_tokens: int = 200,
    cache_read: int = 5000,
    cost: float = 0.01,
) -> str:
    """Build a Claude Code ``--output-format json`` result line."""
    payload: dict[str, Any] = {
        "type": "result",
        "subtype": subtype,
        "is_error": is_error,
        "result": result,
        "session_id": "sess-1",
        "num_turns": turns,
        "total_cost_usd": cost,
        "duration_ms": 1234,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": 0,
        },
    }
    if structured is not None:
        payload["structured_output"] = structured
    return json.dumps(payload)


class RecordingRunner:
    """A :class:`~snoozehire.driver.ProcessRunner` that records the launch and inspects
    the run directory while the "process" is alive."""

    def __init__(self, respond: Callable[[CapturedRun], ProcessResult] | str) -> None:
        self._respond = respond
        self.runs: list[CapturedRun] = []

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        stdin: str,
        timeout_s: float,
    ) -> ProcessResult:
        captured = CapturedRun(list(argv), dict(env), cwd, stdin, timeout_s)
        _inspect(captured)
        self.runs.append(captured)
        if isinstance(self._respond, str):
            return ProcessResult(0, self._respond, "")
        return self._respond(captured)


def _inspect(captured: CapturedRun) -> None:
    """Look at the run directory while the "process" would be running."""
    if "--mcp-config" in captured.argv:
        path = Path(captured.argv[captured.argv.index("--mcp-config") + 1])
        captured.files["mcp.json"] = path.read_text(encoding="utf-8")
        captured.mcp_mode = stat.S_IMODE(path.stat().st_mode)
    skills_dir = Path(captured.env.get("CLAUDE_CONFIG_DIR", "/nonexistent")) / "skills"
    if skills_dir.is_dir():
        captured.skills = sorted(p.name for p in skills_dir.iterdir())
