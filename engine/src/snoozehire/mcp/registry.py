"""The engine tool registry: modules register handlers, the MCP server dispatches
(ADR-0003, ADR-0007, S3, TM9, PR-6, SEC4).

:class:`HandlerRegistry` implements :class:`~snoozehire.contracts.tools.ToolRegistry`.
Every call is checked in this order, and audited whatever the outcome:

1. the job token's claims allow the tool and have not expired (TM9);
2. the kill switch is not engaged for the token's member (H7). It is read from the
   database on every call, so an engage from any process stops a running model run's
   tools at once, whatever the tool;
3. a handler is registered for it;
4. the arguments validate against the tool's input model, which forbids extra
   fields (S3);
5. the handler runs with the verified :class:`ToolContext`; it must scope everything
   to ``ctx.claims`` (TM2) and return the tool's output model.

Audit records carry the argument *names* and a digest of the arguments, never their
values: form values are personal data and must not spread into logs (SEC1, PV3).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, JsonValue, ValidationError

from snoozehire.contracts.errors import KillSwitchEngaged, SnoozeHireError, ToolAuthError
from snoozehire.contracts.policy import AuditEvent, AuditSink, KillSwitch
from snoozehire.contracts.tools import (
    TOOL_SPECS,
    JobTokenClaims,
    ToolContext,
    ToolHandler,
    ToolName,
    ToolSpec,
)

__all__ = ["HandlerRegistry", "ToolInputInvalid", "ToolNotRegistered"]


class ToolInputInvalid(SnoozeHireError):
    """Tool arguments failed schema validation (S3). ``issues`` names each problem."""

    code = "tool_input_invalid"

    def __init__(self, tool: ToolName, issues: list[str]) -> None:
        super().__init__(f"invalid arguments for {tool.value}: {'; '.join(issues)}")
        self.tool = tool
        self.issues = issues


class ToolNotRegistered(SnoozeHireError):
    """No module registered a handler for the tool in this engine process."""

    code = "tool_not_registered"


def _issues(exc: ValidationError) -> list[str]:
    out: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        where = ".".join(str(p) for p in err["loc"]) or "<root>"
        out.append(f"{where}: {err['msg']}")
    return out


def _args_digest(arguments: Mapping[str, JsonValue]) -> str:
    blob = json.dumps(arguments, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


class HandlerRegistry:
    """Maps tool names to handlers and dispatches calls (implements ``ToolRegistry``)."""

    def __init__(
        self,
        *,
        audit: AuditSink | None = None,
        kill_switch: KillSwitch | None = None,
        count_call: Callable[[ToolContext], None] | None = None,
    ) -> None:
        """``count_call`` counts each authorised call against its run's turn limit and
        raises past it (``ActiveRuns.count_call``, T7)."""
        self._handlers: dict[ToolName, ToolHandler[Any, BaseModel]] = {}
        self._audit = audit
        self._kill_switch = kill_switch
        self._count_call = count_call

    def register[I: BaseModel, O: BaseModel](
        self, name: ToolName, handler: ToolHandler[I, O]
    ) -> None:
        """Register the handler for ``name``; registering a name twice is an error."""
        if name not in TOOL_SPECS:
            msg = f"{name!r} is not an engine tool"
            raise ValueError(msg)
        if name in self._handlers:
            msg = f"a handler for {name.value} is already registered"
            raise ValueError(msg)
        self._handlers[name] = handler

    def names(self) -> frozenset[ToolName]:
        """Names with a registered handler."""
        return frozenset(self._handlers)

    def visible_tools(self, claims: JobTokenClaims) -> list[ToolSpec]:
        """Specs a run with ``claims`` may see: granted, registered and known (TM9)."""
        if claims.is_expired():
            return []
        names = claims.tools & self.names()
        return [TOOL_SPECS[name] for name in sorted(names, key=lambda n: n.value)]

    async def call(
        self, ctx: ToolContext, name: ToolName, arguments: Mapping[str, JsonValue]
    ) -> dict[str, JsonValue]:
        """Authorise, validate, run and audit one tool call; return JSON-safe output.

        Raises :class:`ToolAuthError` when the token does not allow ``name``,
        :class:`KillSwitchEngaged`, :class:`ToolNotRegistered`,
        :class:`ToolInputInvalid`, or whatever
        :class:`SnoozeHireError` the handler raises (gate refusals, parks...).
        """
        spec = TOOL_SPECS[name]
        if not ctx.claims.allows(name):
            await self._record(ctx, name, arguments, "refused:tool_auth")
            msg = f"this run is not allowed to call {name.value}"
            raise ToolAuthError(msg)
        switch = self._kill_switch
        if switch is not None and await switch.is_engaged(ctx.claims.member_id):
            await self._record(ctx, name, arguments, "refused:kill_switch")
            msg = "the kill switch is engaged: this run is stopped (H7)"
            raise KillSwitchEngaged(msg)
        handler = self._handlers.get(name)
        if handler is None:
            await self._record(ctx, name, arguments, "refused:tool_not_registered")
            msg = f"no handler is registered for {name.value}"
            raise ToolNotRegistered(msg)
        if self._count_call is not None:
            try:
                self._count_call(ctx)
            except SnoozeHireError as exc:
                await self._record(ctx, name, arguments, f"refused:{exc.code}")
                raise
        try:
            args = spec.input_model.model_validate(dict(arguments))
        except ValidationError as exc:
            await self._record(ctx, name, arguments, "refused:tool_input_invalid")
            raise ToolInputInvalid(name, _issues(exc)) from None
        try:
            output = await handler(ctx, args)
        except SnoozeHireError as exc:
            await self._record(ctx, name, arguments, f"error:{exc.code}")
            raise
        except Exception:
            await self._record(ctx, name, arguments, "error:internal")
            raise
        if not isinstance(output, spec.output_model):
            await self._record(ctx, name, arguments, "error:bad_output")
            msg = f"handler for {name.value} returned {type(output).__name__}, not {spec.output_model.__name__}"
            raise TypeError(msg)
        await self._record(ctx, name, arguments, "ok")
        return output.model_dump(mode="json")

    async def _record(
        self, ctx: ToolContext, name: ToolName, arguments: Mapping[str, JsonValue], outcome: str
    ) -> None:
        if self._audit is None:
            return
        claims = ctx.claims
        arg_names: list[JsonValue] = [str(k) for k in sorted(arguments)]
        details: dict[str, JsonValue] = {
            "token_id": claims.token_id,
            "request_id": ctx.request_id,
            "arg_names": arg_names,
            "args_sha256": _args_digest(arguments),
        }
        event = AuditEvent(
            member_id=claims.member_id,
            actor="driver",
            action=f"tool.{name.value}",
            target=claims.opportunity_id or "",
            outcome=outcome,
            details=details,
        )
        # Fail closed: a call that cannot be audited is not answered (SEC4). A side
        # effect that already happened stays protected by its idempotency key (R1).
        await self._audit.record(event)
