"""MCP tool handlers for the browser tools (ADR-0003, ADR-0005, TM9, S3).

The spine owns the MCP server and the :class:`~snoozehire.contracts.tools.ToolRegistry`;
:func:`register_browser_tools` adds ``observe``, ``observe_screenshot``, ``act``, ``extract``,
``fill_credential``, ``fill_otp`` and ``submit_application``.

* The session comes from a :class:`SessionProvider` keyed by the verified token claims,
  so a run can only drive its own member's browser for its own opportunity (TM9).
* Model-facing calls must use ``observe`` refs (``e12``); raw selectors are for tier-1
  adapters only (S3).
* Parks and pauses raised by the session are recorded through the provider and turned
  into a clear tool result; secrets never appear in any output (SEC1).
"""

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

from snoozehire.contracts.adapters import ApplySession
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    GateRefusalCode,
    GateRefused,
    KillSwitchEngaged,
    ModulePaused,
    Parked,
    SnoozeHireError,
    ToolAuthError,
)
from snoozehire.contracts.jobs import ParkInfo, ParkReason
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    ActOutput,
    ExtractInput,
    ExtractOutput,
    FillCredentialInput,
    FillOtpInput,
    FillOtpOutput,
    FillOtpStatus,
    JobTokenClaims,
    ObserveInput,
    ObserveOutput,
    ObserveScreenshotInput,
    ObserveScreenshotOutput,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
    ToolContext,
    ToolName,
    ToolOk,
    ToolRegistry,
)

from .services import TakesScreenshots

__all__ = [
    "ActHandler",
    "ExtractHandler",
    "FillCredentialHandler",
    "FillOtpHandler",
    "ObserveHandler",
    "ObserveScreenshotHandler",
    "SessionProvider",
    "SubmitApplicationHandler",
    "register_browser_tools",
]

_REF = re.compile(r"^e\d+$")


@runtime_checkable
class SessionProvider(Protocol):
    """Finds the gated session of a run and records parks (implemented by the spine)."""

    async def session_for(self, claims: JobTokenClaims) -> ApplySession:
        """Return the session for ``claims.member_id`` and ``claims.opportunity_id``.

        Raises :class:`~snoozehire.contracts.errors.ToolAuthError` when none matches.
        """
        ...

    async def park(self, claims: JobTokenClaims, info: ParkInfo) -> None:
        """Park the run's opportunity (E2, B6, H9)."""
        ...


async def _session(provider: SessionProvider, ctx: ToolContext) -> ApplySession:
    claims = ctx.claims
    if claims.opportunity_id is None:
        msg = "browser tools need a token scoped to one opportunity (TM9)"
        raise ToolAuthError(msg)
    session = await provider.session_for(claims)
    if session.member_id != claims.member_id or session.opportunity_id != claims.opportunity_id:
        msg = "session does not belong to this token (TM9)"
        raise ToolAuthError(msg)
    return session


def _require_ref(target: str) -> None:
    if not _REF.fullmatch(target):
        raise GateRefused(GateRefusalCode.UNKNOWN_TARGET, "use an element ref from observe")


async def _park_from(provider: SessionProvider, ctx: ToolContext, exc: SnoozeHireError) -> str:
    """Record the park/pause that ``exc`` means and return a short reason."""
    if isinstance(exc, Parked):
        await provider.park(ctx.claims, exc.info)
        return f"parked ({exc.reason.value})"
    if isinstance(exc, AccountHealthWarning):
        info = ParkInfo(reason=ParkReason.ACCOUNT_WARNING, detail=exc.detail[:500])
        await provider.park(ctx.claims, info)
        return "account warning: every module is paused"
    return exc.code


class ObserveHandler:
    """``observe``: accessibility snapshot with refs."""

    def __init__(self, provider: SessionProvider) -> None:
        self._provider = provider

    async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> ObserveOutput:
        """Handle one call."""
        session = await _session(self._provider, ctx)
        try:
            return await session.observe(args)
        except (Parked, AccountHealthWarning) as exc:
            await _park_from(self._provider, ctx, exc)
            raise


class ObserveScreenshotHandler:
    """``observe_screenshot``: a masked image of the pinned page for the model."""

    def __init__(self, provider: SessionProvider) -> None:
        self._provider = provider

    async def __call__(
        self, ctx: ToolContext, args: ObserveScreenshotInput, /
    ) -> ObserveScreenshotOutput:
        """Handle one call."""
        session = await _session(self._provider, ctx)
        if args.target is not None:
            _require_ref(args.target)
        if not isinstance(session, TakesScreenshots):
            raise GateRefused(GateRefusalCode.UNKNOWN_TARGET, "this browser takes no screenshots")
        try:
            return await session.observe_screenshot(args)
        except (Parked, AccountHealthWarning) as exc:
            await _park_from(self._provider, ctx, exc)
            raise


class ActHandler:
    """``act``: one gated action; Submit controls are refused."""

    def __init__(self, provider: SessionProvider) -> None:
        self._provider = provider

    async def __call__(self, ctx: ToolContext, args: ActInput, /) -> ActOutput:
        """Handle one call."""
        session = await _session(self._provider, ctx)
        try:
            if args.action is not ActAction.CLICK_AT:
                _require_ref(args.target or "")
            return await session.act(args)
        except GateRefused as exc:
            return ActOutput(
                ok=False, refused=exc.refusal, detail=exc.message[:300], page_changed=False
            )
        except (Parked, AccountHealthWarning, KillSwitchEngaged, ModulePaused) as exc:
            reason = await _park_from(self._provider, ctx, exc)
            return ActOutput(ok=False, detail=f"stop: {reason}", page_changed=False)


class ExtractHandler:
    """``extract``: structured fields from the current page."""

    def __init__(self, provider: SessionProvider) -> None:
        self._provider = provider

    async def __call__(self, ctx: ToolContext, args: ExtractInput, /) -> ExtractOutput:
        """Handle one call."""
        session = await _session(self._provider, ctx)
        return await session.extract(args)


class FillCredentialHandler:
    """``fill_credential``: the engine types the secret; it is never returned."""

    def __init__(self, provider: SessionProvider) -> None:
        self._provider = provider

    async def __call__(self, ctx: ToolContext, args: FillCredentialInput, /) -> ToolOk:
        """Handle one call."""
        session = await _session(self._provider, ctx)
        try:
            _require_ref(args.target)
            return await session.fill_credential(args)
        except GateRefused as exc:
            return ToolOk(ok=False, detail=exc.refusal.value)
        except (Parked, AccountHealthWarning, KillSwitchEngaged, ModulePaused) as exc:
            return ToolOk(ok=False, detail=f"stop: {await _park_from(self._provider, ctx, exc)}")


class FillOtpHandler:
    """``fill_otp``: fetch the emailed code or link and enter it; never returned."""

    def __init__(self, provider: SessionProvider) -> None:
        self._provider = provider

    async def __call__(self, ctx: ToolContext, args: FillOtpInput, /) -> FillOtpOutput:
        """Handle one call."""
        session = await _session(self._provider, ctx)
        try:
            if args.target is not None:
                _require_ref(args.target)
            return await session.fill_otp(args)
        except GateRefused as exc:
            return FillOtpOutput(
                status=FillOtpStatus.REFUSED, reads_used=0, detail=exc.refusal.value
            )
        except (Parked, AccountHealthWarning, KillSwitchEngaged, ModulePaused) as exc:
            reason = await _park_from(self._provider, ctx, exc)
            return FillOtpOutput(
                status=FillOtpStatus.REFUSED, reads_used=0, detail=f"stop: {reason}"
            )


class SubmitApplicationHandler:
    """``submit_application``: the only way to press Submit."""

    def __init__(self, provider: SessionProvider) -> None:
        self._provider = provider

    async def __call__(
        self, ctx: ToolContext, args: SubmitApplicationInput, /
    ) -> SubmitApplicationOutput:
        """Handle one call."""
        session = await _session(self._provider, ctx)
        try:
            _require_ref(args.target)
            return await session.submit_application(args)
        except GateRefused as exc:
            return SubmitApplicationOutput(
                status=SubmitStatus.REFUSED, refusal=exc.refusal.value, detail=exc.message[:300]
            )
        except (Parked, AccountHealthWarning) as exc:
            reason = await _park_from(self._provider, ctx, exc)
            return SubmitApplicationOutput(
                status=SubmitStatus.REFUSED, refusal="parked", detail=reason
            )


def register_browser_tools(registry: ToolRegistry, provider: SessionProvider) -> None:
    """Register every browser tool handler on ``registry``."""
    registry.register(ToolName.OBSERVE, ObserveHandler(provider))
    registry.register(ToolName.OBSERVE_SCREENSHOT, ObserveScreenshotHandler(provider))
    registry.register(ToolName.ACT, ActHandler(provider))
    registry.register(ToolName.EXTRACT, ExtractHandler(provider))
    registry.register(ToolName.FILL_CREDENTIAL, FillCredentialHandler(provider))
    registry.register(ToolName.FILL_OTP, FillOtpHandler(provider))
    registry.register(ToolName.SUBMIT_APPLICATION, SubmitApplicationHandler(provider))
