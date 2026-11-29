"""Fixtures for the testbed tests.

The engine's network guard (``engine/tests/conftest.py``) only covers ``engine/tests``,
so this tree has its own: outside ``@pytest.mark.live`` tests, any connection or DNS
lookup for a non-loopback host raises :class:`NetworkBlockedError` (BUILD_BRIEF rule 2).
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest

from testbed import PortalState, Testbed, TestbedSettings, create_testbed
from testbed.walker import Walker

BASE_URL = "http://127.0.0.1:8000"
"""Base URL the ASGI test client pretends to use (same as the shared ``sample_posting``)."""


class NetworkBlockedError(RuntimeError):
    """Raised when a non-live test tries to reach a non-loopback address."""


def _is_local_host(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    name = host.strip().strip("[]").lower()
    if name in {"", "localhost", "localhost.localdomain", "ip6-localhost"}:
        return True
    try:
        ip = ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def _is_local_address(address: object) -> bool:
    if isinstance(address, str | bytes):
        return True  # AF_UNIX path
    if isinstance(address, tuple) and address:
        return _is_local_host(cast("tuple[object, ...]", address)[0])
    return False


@pytest.fixture(autouse=True)
def _block_network(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Refuse non-loopback connections and lookups, except in ``live`` tests."""
    if request.node.get_closest_marker("live") is not None:
        yield
        return
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def guard(address: object) -> None:
        if not _is_local_address(address):
            msg = f"network access to {address!r} is blocked in tests (mark the test 'live')"
            raise NetworkBlockedError(msg)

    def connect(self: socket.socket, address: Any) -> None:
        guard(address)
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        guard(address)
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_local_host(host):
            msg = f"DNS lookup of {host!r} is blocked in tests (mark the test 'live')"
            raise NetworkBlockedError(msg)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield


class FakeClock:
    """A settable clock for expiry tests."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 11, 29, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        """Move time forward."""
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> FakeClock:
    """A fixed clock (29 Nov 2026, 09:00 UTC)."""
    return FakeClock()


@pytest.fixture
def make_testbed(clock: FakeClock) -> Callable[..., Testbed]:
    """Build a testbed with the fake clock; keyword arguments become settings."""

    def build(**settings: Any) -> Testbed:
        return create_testbed(TestbedSettings(**settings), clock=clock)

    return build


@pytest.fixture
def testbed(make_testbed: Callable[..., Testbed]) -> Testbed:
    """A default testbed (in-memory mail, seeded IDs)."""
    return make_testbed(seed=7)


@pytest.fixture
def state(testbed: Testbed) -> PortalState:
    """The default testbed's state."""
    return testbed.state


@pytest.fixture
async def client(testbed: Testbed) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client talking to the default testbed in-process (no sockets)."""
    transport = httpx.ASGITransport(app=testbed.app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as http:
        yield http


@pytest.fixture
def walker(client: httpx.AsyncClient, state: PortalState) -> Walker:
    """An applicant session for Asha Test."""
    return Walker(client, state)
