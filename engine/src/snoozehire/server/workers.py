"""The engine's side of the workers: ``workers.json`` and the supervisor client
(ADR-0001, ADR-0007, ADR-0011, TM3, TM9, H7).

In server mode the spine's Claude Code driver does not start ``claude`` itself: it
hands the prepared command to the member's worker. :class:`SupervisorProcessRunner`
has the same ``run(argv, *, env, cwd, stdin, timeout_s)`` shape as the driver's
process runner, so the driver builds the run exactly as on a laptop and the run
directory is visible at the same path in the worker (shared ``/runs/<member>``).

The supervisor token is read from the engine-only secrets mount for each call and is
never logged. The member's Claude token travels inside ``env`` for one run only.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx
from pydantic import BaseModel, ConfigDict, Field

from snoozehire.contracts.driver import ProcessResult
from snoozehire.contracts.errors import DriverError

from .keys import read_text_secret

__all__ = [
    "RemoteRunResult",
    "SupervisorProcessRunner",
    "WorkerEndpoint",
    "WorkerUnavailable",
    "load_workers",
]


class WorkerUnavailable(DriverError):
    """The member's worker supervisor could not be reached or refused the run."""

    code = "worker_unavailable"


class WorkerEndpoint(BaseModel):
    """How the engine reaches one member's worker (one entry of ``workers.json``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    member_id: str
    service: str
    ip: str
    supervisor_url: str
    cdp_url: str
    novnc_url: str
    mcp_url: str
    runs_dir: str
    token_file: str
    vnc_password_file: str


class _WorkersFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1, le=1)
    workers: list[WorkerEndpoint]


def load_workers(path: Path) -> dict[str, WorkerEndpoint]:
    """Read ``workers.json`` into ``{member_id: endpoint}``."""
    data = _WorkersFile.model_validate_json(path.read_text(encoding="utf-8"))
    return {w.member_id: w for w in data.workers}


@dataclass(frozen=True, slots=True)
class RemoteRunResult(ProcessResult):
    """What the remote process produced: the driver's :class:`ProcessResult`, plus
    whether the supervisor cancelled the run (kill switch, H7)."""

    cancelled: bool = False


class SupervisorProcessRunner:
    """Runs a prepared ``claude -p`` command in the member's worker over HTTP."""

    def __init__(
        self,
        endpoint: WorkerEndpoint,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        connect_timeout_s: float = 10.0,
        timeout_margin_s: float = 30.0,
    ) -> None:
        self._endpoint = endpoint
        self._transport = transport
        self._connect_timeout = connect_timeout_s
        self._margin = timeout_margin_s

    def __repr__(self) -> str:
        return f"SupervisorProcessRunner({self._endpoint.member_id} @ {self._endpoint.ip})"

    def _headers(self) -> dict[str, str]:
        token = read_text_secret(Path(self._endpoint.token_file))
        return {"Authorization": f"Bearer {token}"}

    def _client(self, timeout_s: float) -> httpx.AsyncClient:
        timeout = httpx.Timeout(timeout_s, connect=self._connect_timeout)
        return httpx.AsyncClient(
            base_url=self._endpoint.supervisor_url,
            timeout=timeout,
            transport=self._transport,
            trust_env=False,
        )

    async def _post(self, path: str, body: Mapping[str, object], timeout_s: float) -> object:
        try:
            async with self._client(timeout_s) as client:
                response = await client.post(path, json=dict(body), headers=self._headers())
        except httpx.HTTPError as exc:
            msg = f"worker {self._endpoint.service} is unreachable: {type(exc).__name__}"
            raise WorkerUnavailable(msg) from None
        try:
            payload: object = response.json()
        except json.JSONDecodeError:
            payload = {}
        if response.status_code != 200:
            detail = (
                cast("dict[str, object]", payload).get("error", "")
                if isinstance(payload, dict)
                else ""
            )
            msg = f"worker {self._endpoint.service} refused ({response.status_code}): {detail}"
            raise WorkerUnavailable(msg)
        return payload

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        stdin: str,
        timeout_s: float,
    ) -> RemoteRunResult:
        """Run ``argv`` in the worker; the call waits for the run to finish."""
        body: dict[str, object] = {
            "run_id": uuid.uuid4().hex,
            "argv": list(argv),
            "env": dict(env),
            "cwd": str(cwd),
            "stdin": stdin,
            "timeout_s": timeout_s,
        }
        payload = await self._post("/v1/runs", body, timeout_s + self._margin)
        if not isinstance(payload, dict):
            msg = f"worker {self._endpoint.service} sent an invalid reply"
            raise WorkerUnavailable(msg)
        data = cast("dict[str, object]", payload)
        code = data.get("returncode")
        return RemoteRunResult(
            returncode=code if isinstance(code, int) else None,
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
            timed_out=bool(data.get("timed_out", False)),
            cancelled=bool(data.get("cancelled", False)),
        )

    async def cancel_all(self) -> int:
        """Kill every run in this member's worker (kill switch, H7)."""
        payload = await self._post("/v1/runs/cancel-all", {}, 30.0)
        count = (
            cast("dict[str, object]", payload).get("cancelled", 0)
            if isinstance(payload, dict)
            else 0
        )
        return count if isinstance(count, int) else 0

    async def healthy(self) -> bool:
        """True when the supervisor answers its health check."""
        try:
            async with self._client(10.0) as client:
                response = await client.get("/healthz")
        except httpx.HTTPError:
            return False
        return response.status_code == 200
