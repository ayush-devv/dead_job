"""Per-member workers on the team server (ADR-0007, ADR-0011, TM3, TM9, H7).

In server mode every member has a worker of their own: a Chromium holding their
signed-in LinkedIn and portal sessions (reached over CDP) and a run supervisor that
starts their ``claude`` runs. ``workers.json`` (``snoozehire server install``, read
from ``SNOOZEHIRE_WORKERS_FILE``) says how the engine reaches each one. The engine
never lets one member's work reach another member's worker:

* :class:`WorkerBrowsers` gives each member's jobs the CDP endpoint of **their**
  worker only; a member without a worker entry, or an entry naming someone else, is
  refused (fail closed). The session factory also refuses to attach one CDP endpoint
  for two members, whatever the settings say;
* :class:`WorkerDriver` runs each model step in the step's member's worker, through a
  :class:`~snoozehire.server.workers.SupervisorProcessRunner` of their own, so the
  kill switch cancels only that member's runs. A run with engine tools reaches the
  tool server at the address **that worker** uses for the engine (``mcp_url``), not
  the engine's own bind address (``0.0.0.0`` on the server).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.connectors import ConnectorHealth, SecretStore
from snoozehire.contracts.driver import StepResult, StepSpec, StepStatus, Usage
from snoozehire.driver.claude_code import ClaudeCodeDriver, ClaudeCodeSettings
from snoozehire.mcp.access import ToolAccess, ToolGrant
from snoozehire.mcp.runs import ActiveRun
from snoozehire.server.workers import SupervisorProcessRunner, WorkerEndpoint, WorkerUnavailable

__all__ = ["WORKER_UNAVAILABLE", "WorkerBrowsers", "WorkerDriver"]

WORKER_UNAVAILABLE = "worker_unavailable"
"""Prefix of the error of a step for a member without a worker."""


def _endpoint(workers: Mapping[str, WorkerEndpoint], member_id: MemberId) -> WorkerEndpoint:
    endpoint = workers.get(member_id)
    if endpoint is None:
        msg = f"no worker is configured for member {member_id!r} (workers.json)"
        raise WorkerUnavailable(msg)
    if endpoint.member_id != member_id:
        msg = f"the worker entry for {member_id!r} belongs to another member (TM9)"
        raise WorkerUnavailable(msg)
    return endpoint


class WorkerBrowsers:
    """Each member's browser settings: the shared settings, attached over CDP to that
    member's own worker Chromium (TM9)."""

    def __init__(self, base: BrowserSettings, workers: Mapping[str, WorkerEndpoint]) -> None:
        self._base = base
        self._workers = dict(workers)

    def __call__(self, member_id: MemberId) -> BrowserSettings:
        """The member's settings; raises :class:`WorkerUnavailable` without a worker."""
        endpoint = _endpoint(self._workers, member_id)
        return self._base.model_copy(update={"mode": BrowserMode.CDP, "cdp_url": endpoint.cdp_url})


class _WorkerToolAccess:
    """The engine's tool access, handing a member's runs the MCP URL their worker
    reaches the engine at (``workers.json`` ``mcp_url``)."""

    def __init__(self, inner: ToolAccess, mcp_url: str) -> None:
        self._inner = inner
        self._url = mcp_url

    def grant(self, spec: StepSpec) -> ToolGrant:
        """Issue the step's token (the engine's own grant) with the worker's MCP URL."""
        grant = self._inner.grant(spec)
        return ToolGrant(url=self._url, token=grant.token, claims=grant.claims)

    def release(self, grant: ToolGrant) -> ActiveRun | None:
        """Revoke the run's token and close the run."""
        return self._inner.release(grant)


class WorkerDriver:
    """A :class:`~snoozehire.contracts.driver.BrainDriver` that runs every step in the
    step's member's worker (one :class:`ClaudeCodeDriver` and supervisor per member)."""

    def __init__(
        self,
        settings: ClaudeCodeSettings,
        secrets: SecretStore,
        workers: Mapping[str, WorkerEndpoint],
        *,
        tool_access: ToolAccess | None = None,
    ) -> None:
        self._endpoints = {m: _endpoint(workers, m) for m in workers}
        self._drivers = {
            member_id: ClaudeCodeDriver(
                settings,
                secrets,
                tool_access=(
                    _WorkerToolAccess(tool_access, endpoint.mcp_url)
                    if tool_access is not None
                    else None
                ),
                runner=SupervisorProcessRunner(endpoint),
            )
            for member_id, endpoint in self._endpoints.items()
        }

    @property
    def name(self) -> str:
        """Driver name for run reports."""
        return "claude_code"

    def endpoint_for(self, member_id: MemberId) -> WorkerEndpoint | None:
        """The worker a member's steps run in, or None."""
        return self._endpoints.get(member_id)

    async def run(self, spec: StepSpec) -> StepResult:
        """Run ``spec`` in its member's worker; refuse a member without one."""
        driver = self._drivers.get(spec.member_id)
        if driver is None:
            result = StepResult.failed(
                StepStatus.ERROR,
                f"{WORKER_UNAVAILABLE}: no worker is configured for this member",
                usage=Usage(),
            )
            return result.model_copy(update={"kind": spec.kind, "name": spec.name})
        return await driver.run(spec)

    async def check(self, member_id: str) -> ConnectorHealth:
        """The member's token check, run in their worker (ON7)."""
        driver = self._drivers.get(member_id)
        if driver is None:
            return ConnectorHealth(name="claude_code", ok=False, detail=WORKER_UNAVAILABLE)
        return await driver.check(member_id)

    async def cancel(self, member_id: str | None = None) -> int:
        """Kill a member's running steps in their worker (every member's when None, H7).

        Each worker's supervisor is asked to kill its runs even when this engine holds
        no task for the member (a run orphaned by an engine restart). The workers are
        asked at once, so one unreachable worker never delays the others."""
        members = list(self._drivers) if member_id is None else [member_id]
        drivers = [(m, d) for m in members if (d := self._drivers.get(m)) is not None]
        counts = await asyncio.gather(*(driver.cancel(member) for member, driver in drivers))
        return sum(counts)
