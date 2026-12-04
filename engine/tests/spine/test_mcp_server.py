"""The engine MCP tool server over local HTTP (TM9, S3, SEC4, ADR-0007).

A real uvicorn server on 127.0.0.1 with JSON-RPC calls from ``httpx``: no network
beyond loopback, no model.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, cast

import httpx
import pytest

from snoozehire.contracts.tools import (
    ObserveInput,
    ObserveOutput,
    ObserveScreenshotInput,
    ObserveScreenshotOutput,
    ToolContext,
    ToolName,
)
from snoozehire.mcp import ActiveRuns, EngineToolServer, HandlerRegistry, JobTokenService
from snoozehire.mcp.handlers import register_spine_tools
from tests.contracts.fakes import InMemoryAuditSink


class EchoObserve:
    async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> ObserveOutput:
        return ObserveOutput(url="http://127.0.0.1/form", title=ctx.claims.member_id)


class FakeScreenshot:
    async def __call__(
        self, ctx: ToolContext, args: ObserveScreenshotInput, /
    ) -> ObserveScreenshotOutput:
        return ObserveScreenshotOutput(
            url="http://127.0.0.1/form", width=4, height=3, image_base64="/9j/AA=="
        )


class Boom:
    async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> ObserveOutput:
        msg = "internal detail that must not leak"
        raise RuntimeError(msg)


@dataclass
class Harness:
    server: EngineToolServer
    tokens: JobTokenService
    audit: InMemoryAuditSink
    client: httpx.AsyncClient

    async def rpc(
        self, token: str | None, method: str, params: dict[str, Any] | None = None, **headers: str
    ) -> httpx.Response:
        sent = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **headers,
        }
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params
        return await self.client.post(self.server.url, json=body, headers=sent)

    def token(self, *tools: ToolName, member: str = "asha", opp: str = "opp-1") -> str:
        return self.tokens.issue(member, opp, tools).token.get_secret_value()


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    tokens = JobTokenService()
    audit = InMemoryAuditSink()
    registry = HandlerRegistry(audit=audit)
    registry.register(ToolName.OBSERVE, EchoObserve())
    registry.register(ToolName.OBSERVE_SCREENSHOT, FakeScreenshot())
    registry.register(ToolName.EXTRACT, Boom())  # wrong input type on purpose: never reached
    register_spine_tools(registry, ActiveRuns())
    server = EngineToolServer(registry, tokens)
    await server.start()
    async with httpx.AsyncClient(timeout=10) as client:
        yield Harness(server, tokens, audit, client)
    await server.stop()


def _result(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    payload = cast("dict[str, Any]", response.json())
    assert "error" not in payload, payload
    return cast("dict[str, Any]", payload["result"])


async def test_initialize_and_list_only_granted_tools(harness: Harness) -> None:
    token = harness.token(ToolName.OBSERVE, ToolName.ACT)
    init = _result(
        await harness.rpc(
            token,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
    )
    assert init["serverInfo"]["name"] == "snoozehire"
    tools = _result(await harness.rpc(token, "tools/list", {}))["tools"]
    # ACT is granted but not registered; GET_JOB is registered but not granted.
    assert [t["name"] for t in tools] == ["observe"]
    schema = tools[0]["inputSchema"]
    assert schema["additionalProperties"] is False


async def test_call_tool_returns_structured_output(harness: Harness) -> None:
    token = harness.token(ToolName.OBSERVE)
    result = _result(
        await harness.rpc(token, "tools/call", {"name": "observe", "arguments": {"max_nodes": 5}})
    )
    assert result["isError"] is False
    assert result["structuredContent"]["title"] == "asha"
    assert [e.outcome for e in harness.audit.events] == ["ok"]


async def test_screenshot_reaches_the_model_as_an_image_block(harness: Harness) -> None:
    token = harness.token(ToolName.OBSERVE_SCREENSHOT)
    result = _result(
        await harness.rpc(token, "tools/call", {"name": "observe_screenshot", "arguments": {}})
    )
    assert result["isError"] is False
    image, text = result["content"]
    assert image == {"type": "image", "data": "/9j/AA==", "mimeType": "image/jpeg"}
    assert text["type"] == "text"
    assert "/9j/AA==" not in text["text"]  # never as base64 text
    assert "image_base64" not in result["structuredContent"]
    assert result["structuredContent"]["width"] == 4


@pytest.mark.parametrize("token", [None, "forged-token-value"])
async def test_missing_or_unknown_token_gets_401(harness: Harness, token: str | None) -> None:
    response = await harness.rpc(token, "tools/list", {})
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


async def test_non_bearer_scheme_gets_401(harness: Harness) -> None:
    token = harness.token(ToolName.OBSERVE)
    response = await harness.rpc(None, "tools/list", {}, Authorization=f"Basic {token}")
    assert response.status_code == 401


async def test_revoked_token_gets_401(harness: Harness) -> None:
    issued = harness.tokens.issue("asha", "opp-1", [ToolName.OBSERVE])
    token = issued.token.get_secret_value()
    assert (await harness.rpc(token, "tools/list", {})).status_code == 200
    harness.tokens.revoke(issued.claims.token_id)
    response = await harness.rpc(token, "tools/list", {})
    assert response.status_code == 401
    assert token not in response.text


async def test_tool_not_granted_is_a_tool_error(harness: Harness) -> None:
    token = harness.token(ToolName.GET_JOB)
    result = _result(await harness.rpc(token, "tools/call", {"name": "observe", "arguments": {}}))
    assert result["isError"] is True
    assert "tool_auth" in result["content"][0]["text"]
    assert harness.audit.events[0].outcome == "refused:tool_auth"


async def test_invalid_arguments_are_a_tool_error(harness: Harness) -> None:
    token = harness.token(ToolName.OBSERVE)
    result = _result(
        await harness.rpc(
            token, "tools/call", {"name": "observe", "arguments": {"max_nodes": 5, "eval": "x"}}
        )
    )
    assert result["isError"] is True
    assert "tool_input_invalid" in result["content"][0]["text"]


async def test_unknown_tool_name(harness: Harness) -> None:
    token = harness.token(ToolName.OBSERVE)
    result = _result(
        await harness.rpc(token, "tools/call", {"name": "bash", "arguments": {"cmd": "ls"}})
    )
    assert result["isError"] is True
    assert "unknown_tool" in result["content"][0]["text"]


async def test_internal_errors_do_not_leak(harness: Harness) -> None:
    token = harness.token(ToolName.EXTRACT)
    result = _result(
        await harness.rpc(
            token,
            "tools/call",
            {"name": "extract", "arguments": {"json_schema": {"type": "object"}}},
        )
    )
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "internal_error" in text
    assert "must not leak" not in text


async def test_dns_rebinding_host_is_refused(harness: Harness) -> None:
    token = harness.token(ToolName.OBSERVE)
    response = await harness.rpc(token, "tools/list", {}, Host="evil.example")
    assert response.status_code in {400, 403, 421}


async def test_other_paths_are_not_mcp(harness: Harness) -> None:
    url = harness.server.url.removesuffix("/mcp") + "/other"
    response = await harness.client.get(url)
    assert response.status_code == 404


def test_non_loopback_bind_needs_allowed_hosts() -> None:
    with pytest.raises(ValueError, match="allowed_hosts"):
        EngineToolServer(HandlerRegistry(), JobTokenService(), host="0.0.0.0")  # noqa: S104


async def test_url_before_start_is_an_error() -> None:
    server = EngineToolServer(HandlerRegistry(), JobTokenService())
    assert not server.running
    with pytest.raises(RuntimeError):
        _ = server.url
    await server.stop()  # stopping a stopped server is a no-op
