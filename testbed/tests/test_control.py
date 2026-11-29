"""The control API is off by default and needs its header token (B4: no OTP leaks)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from testbed import JOB_FOR, Scenario, Testbed
from testbed.control import CONTROL_HEADER, control_router
from testbed.walker import Walker

from .conftest import BASE_URL

TOKEN = "control-token-for-tests"


@pytest.fixture
async def controlled(
    make_testbed: Callable[..., Testbed],
) -> AsyncIterator[tuple[Testbed, httpx.AsyncClient]]:
    tb = make_testbed(control_token=TOKEN)
    transport = httpx.ASGITransport(app=tb.app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as http:
        yield tb, http


async def test_disabled_by_default(client: httpx.AsyncClient) -> None:
    response = await client.get("/_testbed/state", headers={CONTROL_HEADER: TOKEN})
    assert response.status_code == 404


@pytest.mark.parametrize("headers", [{}, {CONTROL_HEADER: "wrong"}, {CONTROL_HEADER: ""}])
async def test_token_is_required(
    controlled: tuple[Testbed, httpx.AsyncClient], headers: dict[str, str]
) -> None:
    _, http = controlled
    for method, path in (("GET", "/_testbed/state"), ("POST", "/_testbed/reset")):
        response = await http.request(method, path, headers=headers)
        assert response.status_code == 404
        assert "text/html" in response.headers["content-type"], "looks like any missing page"


async def test_state_reset_and_linkedin_switch(
    controlled: tuple[Testbed, httpx.AsyncClient],
) -> None:
    tb, http = controlled
    await Walker(http, tb.state).complete(JOB_FOR[Scenario.STANDARD])
    headers = {CONTROL_HEADER: TOKEN}
    snapshot = (await http.get("/_testbed/state", headers=headers)).json()
    assert len(snapshot["submissions"]) == 1
    assert snapshot["submissions"][0]["accepted"] is True
    assert len(snapshot["emails"]) == 1
    assert snapshot["linkedin_blocked"] is False

    switched = await http.post("/_testbed/linkedin-blocked?blocked=true", headers=headers)
    assert switched.json() == {"ok": True, "linkedin_blocked": True}
    assert tb.state.linkedin_blocked

    assert (await http.post("/_testbed/reset", headers=headers)).json() == {"ok": True}
    assert tb.state.submissions() == []
    assert tb.state.applications() == []
    assert not tb.state.linkedin_blocked


def test_empty_token_is_rejected(testbed: Testbed) -> None:
    with pytest.raises(ValueError, match="non-empty token"):
        control_router(testbed.state, "")
