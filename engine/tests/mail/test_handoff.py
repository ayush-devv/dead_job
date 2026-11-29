"""OTP hand-off: the engine types the code, the tool output never carries it (B4, BF4, SEC1)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import SecretStr

from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.tools import FillOtpStatus, OtpKind
from snoozehire.mail.handoff import OtpHandoff, OtpSink, build_otp_request
from tests.contracts.fakes import InMemoryPolicy
from tests.mail.conftest import NOW, ConnectorFactory
from tests.mail.fakes import FakeGmail, MemorySecretStore, make_email


class RecordingSink:
    """Stands in for the browser field."""

    def __init__(self) -> None:
        self.typed: list[SecretStr] = []
        self.opened: list[SecretStr] = []

    async def type_code(self, code: SecretStr) -> None:
        self.typed.append(code)

    async def open_link(self, link: SecretStr) -> None:
        self.opened.append(link)


async def test_code_goes_to_the_sink_not_the_output(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.deliver(
        make_email(
            sender="no-reply@greenhouse-mail.io",
            subject="Verify",
            text="Your verification code is 246810",
        ),
        received_at=NOW + timedelta(seconds=5),
    )
    sink = RecordingSink()
    assert isinstance(sink, OtpSink)
    request = build_otp_request(
        "asha",
        "opp-1",
        portal=PortalKind.GREENHOUSE,
        apply_url=None,
        form_id="apply",
        requested_at=NOW,
    )
    output = await OtpHandoff(make_connector()).fill(request, sink)
    assert output.status is FillOtpStatus.FILLED
    assert [c.get_secret_value() for c in sink.typed] == ["246810"]
    assert "246810" not in output.model_dump_json()


async def test_link_is_opened(gmail: FakeGmail, make_connector: ConnectorFactory) -> None:
    html = '<a href="https://boards.greenhouse.io/verify?token=zz9">Verify email</a>'
    gmail.deliver(
        make_email(
            sender="no-reply@greenhouse-mail.io", subject="Verify your email", text="x", html=html
        ),
        received_at=NOW + timedelta(seconds=5),
    )
    sink = RecordingSink()
    request = build_otp_request(
        "asha",
        "opp-1",
        portal=PortalKind.GREENHOUSE,
        apply_url=None,
        kind=OtpKind.LINK,
        requested_at=NOW,
    )
    output = await OtpHandoff(make_connector()).fill(request, sink)
    assert output.status is FillOtpStatus.LINK_OPENED
    assert [link.get_secret_value() for link in sink.opened] == [
        "https://boards.greenhouse.io/verify?token=zz9"
    ]
    assert "token" not in output.model_dump_json()


async def test_not_found_says_park(make_connector: ConnectorFactory) -> None:
    request = build_otp_request(
        "asha", "opp-1", portal=PortalKind.GREENHOUSE, apply_url=None, requested_at=NOW
    )
    output = await OtpHandoff(make_connector()).fill(request, RecordingSink())
    assert output.status is FillOtpStatus.NOT_FOUND
    assert output.reads_used == 2
    assert "needs_code" in output.detail


async def test_kill_switch_refuses(
    make_connector: ConnectorFactory, policy: InMemoryPolicy
) -> None:
    await policy.kill_switch.engage(member_id="asha", reason="stop", actor="member:asha")
    request = build_otp_request(
        "asha", "opp-1", portal=PortalKind.GREENHOUSE, apply_url=None, requested_at=NOW
    )
    sink = RecordingSink()
    output = await OtpHandoff(make_connector()).fill(request, sink)
    assert output.status is FillOtpStatus.REFUSED
    assert output.detail == "kill_switch"
    assert sink.typed == []


async def test_missing_app_password_refuses(make_connector: ConnectorFactory) -> None:
    request = build_otp_request(
        "asha", "opp-1", portal=PortalKind.GREENHOUSE, apply_url=None, requested_at=NOW
    )
    output = await OtpHandoff(make_connector(secrets=MemorySecretStore())).fill(
        request, RecordingSink()
    )
    assert output.status is FillOtpStatus.REFUSED


def test_build_request_needs_a_sender_domain() -> None:
    with pytest.raises(ValueError, match="no OTP sender domain"):
        build_otp_request(
            "asha", "opp-1", portal=PortalKind.UNKNOWN, apply_url="http://127.0.0.1:8000/x"
        )
    request = build_otp_request(
        "asha",
        "opp-1",
        portal=PortalKind.TESTBED,
        apply_url="http://127.0.0.1:8000/x",
        extra_sender_domains=("acme-careers.example",),
    )
    assert request.sender_domains == ["acme-careers.test", "acme-careers.example"]
    assert request.max_reads == 2
