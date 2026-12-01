"""Shared pytest fixtures for every engine test.

* A synthetic persona, **Asha Test** (asha.test@example.com). Never use real people,
  real companies from anyone's job search, or real job IDs in fixtures.
* Temporary SQLite URLs (sync and async) under ``tmp_path``.
* A :class:`FakeDriver`, so no test ever calls a real model (BUILD_BRIEF rule 2).
* A network guard: outside tests marked ``live``, any connection to a non-loopback
  address raises :class:`NetworkBlockedError` (BUILD_BRIEF rule 2).
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from snoozehire.contracts.config import LocationConfig, SnoozeHireConfig
from snoozehire.contracts.driver import FakeDriver
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    Location,
    PortalKind,
    SourceKind,
    SourceRef,
    WorkMode,
)
from snoozehire.contracts.resume import (
    ContactInfo,
    FactBank,
    FactBankItem,
    FactKind,
    FactSource,
    ImportFormat,
    Level,
    Profile,
    WorkAuthorization,
)

# --------------------------------------------------------------------------- persona


@dataclass(frozen=True, slots=True)
class Persona:
    """The synthetic test persona used across all fixtures."""

    member_id: str
    full_name: str
    email: str
    phone: str
    city: str
    country: str
    portfolio: str


ASHA = Persona(
    member_id="asha",
    full_name="Asha Test",
    email="asha.test@example.com",
    phone="+1-555-0100",
    city="Pune",
    country="IN",
    portfolio="https://example.com/asha-test",
)
"""Asha Test: a fictional backend engineer. 555-01xx numbers are reserved for fiction."""


@pytest.fixture
def asha() -> Persona:
    """The synthetic persona."""
    return ASHA


@pytest.fixture
def member_id() -> str:
    """Asha's member ID."""
    return ASHA.member_id


@pytest.fixture
def asha_contact() -> ContactInfo:
    """Asha's contact details."""
    return ContactInfo(
        full_name=ASHA.full_name,
        email=ASHA.email,
        phone=ASHA.phone,
        city=ASHA.city,
        country=ASHA.country,
        links={"portfolio": ASHA.portfolio},
    )


@pytest.fixture
def asha_profile(asha_contact: ContactInfo) -> Profile:
    """Asha's profile: SDE 2, authorised to work in India without sponsorship."""
    return Profile(
        member_id=ASHA.member_id,
        version=1,
        contact=asha_contact,
        level=Level.SDE_2,
        work_authorization=[
            WorkAuthorization(country="IN", needs_sponsorship=False, authorized=True, citizen=True)
        ],
        notice_period_days=30,
        preferred_cities=["Pune", "Hyderabad"],
        standing_answers={"eeo_gender": "prefer not to say"},
    )


def _fact(fid: str, kind: FactKind, text: str, **extra: object) -> FactBankItem:
    source = FactSource(file_name="asha_test_resume.md", format=ImportFormat.MARKDOWN)
    return FactBankItem.model_validate(
        {"id": fid, "kind": kind, "text": text, "source": source, **extra}
    )


@pytest.fixture
def asha_fact_bank() -> FactBank:
    """A small fact bank for Asha at a fictional company."""
    return FactBank(
        member_id=ASHA.member_id,
        version=1,
        items=[
            _fact(
                "role-1",
                FactKind.ROLE,
                "Software Engineer, Example Corp",
                start="2022-07",
                end="present",
                locked=True,
            ),
            _fact(
                "bullet-1",
                FactKind.BULLET,
                "Built a FastAPI service handling 2,000 requests per second",
                parent_id="role-1",
                skills=["Python", "FastAPI"],
            ),
            _fact(
                "bullet-2",
                FactKind.BULLET,
                "Cut PostgreSQL query latency by 40% with better indexes",
                parent_id="role-1",
                skills=["PostgreSQL", "SQL"],
            ),
            _fact("skill-python", FactKind.SKILL, "Python", years=4.0),
            _fact("skill-fastapi", FactKind.SKILL, "FastAPI", years=2.5),
            _fact("skill-postgres", FactKind.SKILL, "PostgreSQL", years=3.0),
            _fact("edu-1", FactKind.EDUCATION, "B.Tech in Computer Science, Example University"),
        ],
    )


@pytest.fixture
def asha_config() -> SnoozeHireConfig:
    """A config targeting Pune and Hyderabad in India."""
    return SnoozeHireConfig(
        member_id=ASHA.member_id,
        timezone="Asia/Kolkata",
        locations=LocationConfig(cities=["Pune", "Hyderabad"], countries=["IN"]),
    )


@pytest.fixture
def sample_posting() -> JobPosting:
    """A posting on the local testbed portal (no real company, no real job ID)."""
    return JobPosting(
        title="Backend Engineer II",
        company="Acme Careers Testbed",
        locations=[Location(raw="Pune, India", city="Pune", country="IN")],
        work_mode=WorkMode.HYBRID,
        description="We need Python, FastAPI and PostgreSQL. 2+ years.",
        description_language="en",
        apply_route=ApplyRoute(
            kind=ApplyRouteKind.EXTERNAL_PORTAL,
            url="http://127.0.0.1:8000/jobs/backend-1",
            portal=PortalKind.TESTBED,
        ),
        source_refs=[SourceRef(source=SourceKind.TESTBED, source_job_id="backend-1")],
        requisition_id="TB-0001",
    )


# --------------------------------------------------------------------------- storage


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """A per-test member data directory."""
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def sqlite_path(tmp_path: Path) -> Path:
    """Path of a per-test SQLite database file (not created)."""
    return tmp_path / "snoozehire.db"


@pytest.fixture
def sqlite_url(sqlite_path: Path) -> str:
    """Synchronous SQLAlchemy URL for a per-test SQLite file (POSIX path, so Windows works)."""
    return f"sqlite:///{sqlite_path.as_posix()}"


@pytest.fixture
def async_sqlite_url(sqlite_path: Path) -> str:
    """Async (aiosqlite) SQLAlchemy URL for the same per-test SQLite file."""
    return f"sqlite+aiosqlite:///{sqlite_path.as_posix()}"


# --------------------------------------------------------------------------- driver


@pytest.fixture
def fake_driver() -> FakeDriver:
    """An empty scripted driver; queue results with ``fake_driver.queue(...)``."""
    return FakeDriver()


# --------------------------------------------------------------------------- network guard


class NetworkBlockedError(RuntimeError):
    """Raised when a non-live test tries to reach a non-loopback address."""


_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


def _is_local_host(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    name = host.strip().strip("[]").lower()
    if name in _LOCAL_NAMES or name == "":
        return True
    try:
        ip = ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    return ip.is_loopback or ip.is_unspecified or (mapped is not None and mapped.is_loopback)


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
    """Refuse connections to anything but loopback, except in ``@pytest.mark.live`` tests."""
    if request.node.get_closest_marker("live") is not None:
        yield
        return

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def connect(self: socket.socket, address: object) -> None:
        if not _is_local_address(address):
            msg = f"network access to {address!r} is blocked in tests (mark the test 'live')"
            raise NetworkBlockedError(msg)
        real_connect(self, cast("tuple[str, int]", address))

    def connect_ex(self: socket.socket, address: object) -> int:
        if not _is_local_address(address):
            msg = f"network access to {address!r} is blocked in tests (mark the test 'live')"
            raise NetworkBlockedError(msg)
        return real_connect_ex(self, cast("tuple[str, int]", address))

    def getaddrinfo(
        host: bytes | str | None, port: bytes | str | int | None, *args: int, **kwargs: int
    ) -> list[
        tuple[
            socket.AddressFamily,
            socket.SocketKind,
            int,
            str,
            tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
        ]
    ]:
        if not _is_local_host(host):
            msg = f"DNS lookup of {host!r} is blocked in tests (mark the test 'live')"
            raise NetworkBlockedError(msg)
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield


_SELECTS_LIVE = re.compile(r"(?<!not )\blive\b")


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    """Run ``-m live`` selections one test at a time, whatever ``-n auto`` says.

    Live tests share real accounts, sites and model budgets; parallel workers would hit
    them at the same time. Every other run keeps xdist's own worker count.
    """
    if _SELECTS_LIVE.search(str(config.getoption("markexpr", "") or "")):
        return 0
    return None
