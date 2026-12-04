"""The browser MCP tool handlers, through the real ``register_browser_tools`` and the
spine's real :class:`HandlerRegistry` (ADR-0003, ADR-0005, TM9, SEC1, BF4, S7).

The session is a scripted fake that raises what a gated session raises, so every
translation the handlers do is exercised: refusals, parks (recorded through the
provider), account warnings, the kill switch and pauses, and the TM9 check that the
session belongs to the token. No browser, no network.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import pytest
from pydantic import JsonValue

from snoozehire.browser.tools import register_browser_tools
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    Blocked,
    GateRefusalCode,
    GateRefused,
    KillSwitchEngaged,
    ModulePaused,
    Parked,
    ToolAuthError,
)
from snoozehire.contracts.jobs import ParkInfo, ParkReason
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    ActOutput,
    EvidenceKind,
    EvidenceRef,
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
)
from snoozehire.mcp.registry import HandlerRegistry

MEMBER = "asha"
OPP = "opp-1"
_BROWSER_TOOLS = frozenset(
    {
        ToolName.OBSERVE,
        ToolName.OBSERVE_SCREENSHOT,
        ToolName.ACT,
        ToolName.EXTRACT,
        ToolName.FILL_CREDENTIAL,
        ToolName.FILL_OTP,
        ToolName.SUBMIT_APPLICATION,
    }
)


class ScriptedSession:
    """An ``ApplySession`` whose calls raise or return what ``script`` says."""

    def __init__(
        self,
        *,
        member_id: str = MEMBER,
        opportunity_id: str = OPP,
        script: Mapping[str, object] | None = None,
        **calls: object,
    ) -> None:
        self._member_id = member_id
        self._opportunity_id = opportunity_id
        self.script: dict[str, object] = {**(script or {}), **calls}
        self.calls: list[tuple[str, object]] = []

    @property
    def member_id(self) -> str:
        return self._member_id

    @property
    def opportunity_id(self) -> str:
        return self._opportunity_id

    def _play(self, name: str, request: object, default: object) -> Any:
        self.calls.append((name, request))
        outcome = self.script.get(name, default)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def current_url(self) -> str:
        return "http://127.0.0.1:8000/apply"

    async def goto(self, url: str) -> None:
        self._play("goto", url, None)

    async def html(self) -> str:
        return "<form></form>"

    async def observe(self, request: ObserveInput) -> ObserveOutput:
        return self._play("observe", request, ObserveOutput(url="http://127.0.0.1/a", title="A"))

    async def observe_screenshot(self, request: ObserveScreenshotInput) -> ObserveScreenshotOutput:
        default = ObserveScreenshotOutput(
            url="http://127.0.0.1/a", width=4, height=3, image_base64="/9j/AA=="
        )
        return self._play("observe_screenshot", request, default)

    async def act(self, request: ActInput) -> ActOutput:
        return self._play("act", request, ActOutput(ok=True))

    async def extract(self, request: ExtractInput) -> ExtractOutput:
        return self._play("extract", request, ExtractOutput(data={"title": "Engineer"}))

    async def fill_credential(self, request: FillCredentialInput) -> ToolOk:
        return self._play("fill_credential", request, ToolOk(ok=True, detail="password typed"))

    async def fill_otp(self, request: FillOtpInput) -> FillOtpOutput:
        default = FillOtpOutput(status=FillOtpStatus.FILLED, reads_used=1, detail="code entered")
        return self._play("fill_otp", request, default)

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        default = SubmitApplicationOutput(status=SubmitStatus.SUBMITTED, detail="Thanks")
        return self._play("submit_application", request, default)

    async def save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        return EvidenceRef(kind=kind, path=f"/evidence/{label}", sha256="0" * 64)


class Provider:
    """A ``SessionProvider`` that records parks."""

    def __init__(self, session: ScriptedSession | None) -> None:
        self.session = session
        self.parks: list[ParkInfo] = []

    async def session_for(self, claims: JobTokenClaims) -> ScriptedSession:
        if self.session is None:
            msg = "no active run for this job token"
            raise ToolAuthError(msg)
        return self.session

    async def park(self, claims: JobTokenClaims, info: ParkInfo) -> None:
        del claims
        self.parks.append(info)


def _ctx(*, opportunity_id: str | None = OPP) -> ToolContext:
    now = utc_now()
    return ToolContext(
        claims=JobTokenClaims(
            token_id="tok-1",
            member_id=MEMBER,
            opportunity_id=opportunity_id,
            tools=_BROWSER_TOOLS,
            issued_at=now,
            expires_at=now + timedelta(minutes=30),
        )
    )


def _registry(provider: Provider) -> HandlerRegistry:
    registry = HandlerRegistry()
    register_browser_tools(registry, provider)
    return registry


async def _call(
    provider: Provider, name: ToolName, args: dict[str, JsonValue], **ctx: Any
) -> JsonValue:
    return await _registry(provider).call(_ctx(**ctx), name, args)


def test_every_browser_tool_is_registered() -> None:
    assert _registry(Provider(ScriptedSession())).names() >= _BROWSER_TOOLS


# --------------------------------------------------------------------------- TM9


@pytest.mark.parametrize(
    "session",
    [ScriptedSession(member_id="bob"), ScriptedSession(opportunity_id="opp-2")],
    ids=["other-member", "other-opportunity"],
)
async def test_a_session_of_another_member_or_job_is_refused(session: ScriptedSession) -> None:
    provider = Provider(session)
    calls: list[tuple[ToolName, dict[str, JsonValue]]] = [
        (ToolName.OBSERVE, {}),
        (ToolName.OBSERVE_SCREENSHOT, {}),
        (ToolName.EXTRACT, {"json_schema": {"type": "object"}}),
        (ToolName.ACT, {"target": "e1", "action": "click"}),
        (ToolName.FILL_OTP, {"target": "e1"}),
        (ToolName.SUBMIT_APPLICATION, {"target": "e1"}),
    ]
    for name, args in calls:
        with pytest.raises(ToolAuthError):
            await _call(provider, name, args)
    assert session.calls == []


async def test_a_token_without_an_opportunity_reaches_no_browser() -> None:
    session = ScriptedSession()
    with pytest.raises(ToolAuthError):
        await _call(Provider(session), ToolName.OBSERVE, {}, opportunity_id=None)
    assert session.calls == []


async def test_no_active_run_means_no_session() -> None:
    with pytest.raises(ToolAuthError):
        await _call(Provider(None), ToolName.OBSERVE, {})


# --------------------------------------------------------------------------- observe / extract


async def test_observe_and_extract_return_the_session_output() -> None:
    provider = Provider(ScriptedSession())
    observed = await _call(provider, ToolName.OBSERVE, {})
    assert isinstance(observed, dict)
    assert observed["title"] == "A"
    extracted = await _call(provider, ToolName.EXTRACT, {"json_schema": {"type": "object"}})
    assert isinstance(extracted, dict)
    assert extracted["data"] == {"title": "Engineer"}


async def test_observe_records_a_park_and_an_account_warning_before_raising() -> None:
    captcha = Blocked(ParkReason.CAPTCHA, "a CAPTCHA", action="solve it")
    provider = Provider(ScriptedSession(observe=captcha))
    with pytest.raises(Blocked):
        await _call(provider, ToolName.OBSERVE, {})
    assert [p.reason for p in provider.parks] == [ParkReason.CAPTCHA]

    warning = AccountHealthWarning("linkedin.com", "unusual activity")
    provider = Provider(ScriptedSession(observe=warning))
    with pytest.raises(AccountHealthWarning):
        await _call(provider, ToolName.OBSERVE, {})
    assert [p.reason for p in provider.parks] == [ParkReason.ACCOUNT_WARNING]
    assert provider.parks[0].detail == "unusual activity"


# --------------------------------------------------------------------------- observe_screenshot


async def test_observe_screenshot_returns_the_image_and_takes_refs_only() -> None:
    session = ScriptedSession()
    provider = Provider(session)
    shot = await _call(provider, ToolName.OBSERVE_SCREENSHOT, {"target": "e3"})
    assert isinstance(shot, dict)
    assert shot["image_base64"] == "/9j/AA=="
    assert shot["media_type"] == "image/jpeg"
    with pytest.raises(GateRefused):
        await _call(provider, ToolName.OBSERVE_SCREENSHOT, {"target": "css=#password"})
    assert [name for name, _ in session.calls] == ["observe_screenshot"]


async def test_observe_screenshot_records_a_park_before_raising() -> None:
    captcha = Blocked(ParkReason.CAPTCHA, "a CAPTCHA", action="solve it")
    provider = Provider(ScriptedSession(observe_screenshot=captcha))
    with pytest.raises(Blocked):
        await _call(provider, ToolName.OBSERVE_SCREENSHOT, {})
    assert [p.reason for p in provider.parks] == [ParkReason.CAPTCHA]


async def test_click_at_reaches_the_session_without_a_ref() -> None:
    session = ScriptedSession()
    out = await _call(Provider(session), ToolName.ACT, {"action": "click_at", "x": 5, "y": 7})
    assert isinstance(out, dict)
    assert out["ok"] is True
    request = session.calls[0][1]
    assert isinstance(request, ActInput)
    assert (request.action, request.x, request.y) == (ActAction.CLICK_AT, 5, 7)


# --------------------------------------------------------------------------- act


async def test_act_takes_refs_only() -> None:
    session = ScriptedSession()
    reply = await _call(
        Provider(session), ToolName.ACT, {"target": "css=#submit", "action": "click"}
    )
    assert isinstance(reply, dict)
    assert reply["ok"] is False
    assert reply["refused"] == GateRefusalCode.UNKNOWN_TARGET.value
    assert session.calls == []  # a raw selector never reaches the session (S3)


@pytest.mark.parametrize(
    ("error", "detail", "parked"),
    [
        (Parked(ParkReason.STUCK, "same click twice"), "stop: parked (stuck)", True),
        (
            AccountHealthWarning("linkedin.com", "restricted"),
            "stop: account warning: every module is paused",
            True,
        ),
        (KillSwitchEngaged("member asked"), "stop: kill_switch", False),
        (ModulePaused("apply", "manual"), "stop: module_paused", False),
    ],
)
async def test_act_turns_stops_into_a_clear_result(
    error: Exception, detail: str, parked: bool
) -> None:
    provider = Provider(ScriptedSession(act=error))
    reply = await _call(provider, ToolName.ACT, {"target": "e3", "action": "click"})
    assert isinstance(reply, dict)
    assert reply["ok"] is False
    assert reply["detail"] == detail
    assert bool(provider.parks) is parked


async def test_act_turns_a_gate_refusal_into_a_refused_result() -> None:
    refusal = GateRefused(GateRefusalCode.SUBMIT_LIKE_CONTROL, "Submit application")
    reply = await _call(
        Provider(ScriptedSession(act=refusal)), ToolName.ACT, {"target": "e3", "action": "click"}
    )
    assert isinstance(reply, dict)
    assert reply["refused"] == GateRefusalCode.SUBMIT_LIKE_CONTROL.value


# --------------------------------------------------------------------------- fill_credential


async def test_fill_credential_types_inside_the_engine_and_returns_no_secret() -> None:
    session = ScriptedSession()
    reply = await _call(
        Provider(session), ToolName.FILL_CREDENTIAL, {"target": "e4", "field": "password"}
    )
    assert reply == {"ok": True, "detail": "password typed"}
    assert [c[0] for c in session.calls] == ["fill_credential"]


@pytest.mark.parametrize(
    ("script", "detail"),
    [
        (
            {"fill_credential": GateRefused(GateRefusalCode.OFF_DOMAIN_TYPING, "x")},
            "off_domain_typing",
        ),
        ({"fill_credential": KillSwitchEngaged("stop")}, "stop: kill_switch"),
        (
            {"fill_credential": Parked(ParkReason.SIGN_IN_REQUIRED, "expired")},
            "stop: parked (sign_in_required)",
        ),
    ],
)
async def test_fill_credential_refusals_and_stops(script: dict[str, object], detail: str) -> None:
    provider = Provider(ScriptedSession(script=script))
    reply = await _call(provider, ToolName.FILL_CREDENTIAL, {"target": "e4", "field": "password"})
    assert reply == {"ok": False, "detail": detail}


async def test_fill_credential_takes_refs_only() -> None:
    session = ScriptedSession()
    reply = await _call(
        Provider(session), ToolName.FILL_CREDENTIAL, {"target": "css=#pw", "field": "password"}
    )
    assert reply == {"ok": False, "detail": GateRefusalCode.UNKNOWN_TARGET.value}
    assert session.calls == []


# --------------------------------------------------------------------------- fill_otp


async def test_fill_otp_enters_the_code_and_never_returns_it() -> None:
    session = ScriptedSession()
    reply = await _call(Provider(session), ToolName.FILL_OTP, {"target": "e5"})
    assert isinstance(reply, dict)
    assert reply["status"] == FillOtpStatus.FILLED.value
    assert set(reply) <= {"status", "reads_used", "detail"}
    link = await _call(Provider(session), ToolName.FILL_OTP, {"kind": "link"})
    assert isinstance(link, dict)
    assert link["status"] == FillOtpStatus.FILLED.value


@pytest.mark.parametrize(
    ("args", "script", "detail"),
    [
        ({"target": "css=#code"}, {}, GateRefusalCode.UNKNOWN_TARGET.value),
        ({"target": "e5"}, {"fill_otp": GateRefused(GateRefusalCode.GATE_CLOSED)}, "gate_closed"),
        ({"target": "e5"}, {"fill_otp": ModulePaused("apply")}, "stop: module_paused"),
        (
            {"target": "e5"},
            {"fill_otp": Blocked(ParkReason.BOT_WALL, "403")},
            "stop: parked (bot_wall)",
        ),
    ],
)
async def test_fill_otp_refusals_and_stops(
    args: dict[str, JsonValue], script: dict[str, object], detail: str
) -> None:
    provider = Provider(ScriptedSession(script=script))
    reply = await _call(provider, ToolName.FILL_OTP, args)
    assert isinstance(reply, dict)
    assert reply["status"] == FillOtpStatus.REFUSED.value
    assert reply["detail"] == detail


# --------------------------------------------------------------------------- submit


async def test_submit_application_passes_the_gate_output_through() -> None:
    reply = await _call(Provider(ScriptedSession()), ToolName.SUBMIT_APPLICATION, {"target": "e9"})
    assert isinstance(reply, dict)
    assert reply["status"] == SubmitStatus.SUBMITTED.value


async def test_submit_application_refusals_and_parks() -> None:
    refused = await _call(
        Provider(ScriptedSession(submit_application=GateRefused(GateRefusalCode.EVIDENCE_MISSING))),
        ToolName.SUBMIT_APPLICATION,
        {"target": "e9"},
    )
    assert isinstance(refused, dict)
    assert refused["status"] == SubmitStatus.REFUSED.value
    assert refused["refusal"] == GateRefusalCode.EVIDENCE_MISSING.value

    provider = Provider(
        ScriptedSession(submit_application=Blocked(ParkReason.CAPTCHA, "a CAPTCHA appeared"))
    )
    parked = await _call(provider, ToolName.SUBMIT_APPLICATION, {"target": "e9"})
    assert isinstance(parked, dict)
    assert parked["status"] == SubmitStatus.REFUSED.value
    assert parked["refusal"] == "parked"
    assert parked["detail"] == "parked (captcha)"
    assert [p.reason for p in provider.parks] == [ParkReason.CAPTCHA]

    provider = Provider(
        ScriptedSession(submit_application=AccountHealthWarning("linkedin.com", "restricted"))
    )
    warned = await _call(provider, ToolName.SUBMIT_APPLICATION, {"target": "e9"})
    assert isinstance(warned, dict)
    assert warned["refusal"] == "parked"
    assert [p.reason for p in provider.parks] == [ParkReason.ACCOUNT_WARNING]

    session = ScriptedSession()
    raw = await _call(Provider(session), ToolName.SUBMIT_APPLICATION, {"target": "css=#go"})
    assert isinstance(raw, dict)
    assert raw["refusal"] == GateRefusalCode.UNKNOWN_TARGET.value
    assert session.calls == []
