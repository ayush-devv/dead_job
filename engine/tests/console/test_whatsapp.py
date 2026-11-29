"""WhatsApp Cloud API client and notifier against a local fake Graph API (E6, ADR-0008)."""

from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from snoozehire.console.memory import InMemoryConfigStore
from snoozehire.contracts.config import NotifyConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import Notification, NotificationKind
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.notify.text import one_line
from snoozehire.notify.whatsapp import (
    SERVER_SECRETS_OWNER,
    WhatsAppCloudClient,
    WhatsAppError,
    WhatsAppNotifier,
    WhatsAppSettings,
    normalize_number,
)
from tests.console.fakes import InMemorySecretStore
from tests.console.graph_fake import ACCESS_TOKEN, FAILING_NUMBER, GraphFake, serve_on_localhost

PHONE_ID = "100000000000002"


def _settings(api_base: str = "http://127.0.0.1:9", **extra: object) -> WhatsAppSettings:
    return WhatsAppSettings.model_validate(
        {"enabled": True, "api_base": api_base, "phone_number_id": PHONE_ID, **extra}
    )


def _secrets(token: str = ACCESS_TOKEN) -> InMemorySecretStore:
    return InMemorySecretStore({f"vault://{SERVER_SECRETS_OWNER}/whatsapp/access_token": token})


def _client(
    graph: GraphFake, settings: WhatsAppSettings, secrets: InMemorySecretStore
) -> WhatsAppCloudClient:
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=graph.app))
    return WhatsAppCloudClient(settings, secrets, http=http)


def _configs(number: str | None = "+15550100123") -> InMemoryConfigStore:
    return InMemoryConfigStore(
        [SnoozeHireConfig(member_id="asha", notify=NotifyConfig(whatsapp_number=number))]
    )


def test_normalize_number() -> None:
    assert normalize_number("15550100123") == "+15550100123"
    assert normalize_number("+1 (555) 010-0123") == "+15550100123"
    assert normalize_number("1 555 0100-123") == "+15550100123"  # the docstring example
    assert normalize_number("abc") == ""


def test_settings_validation() -> None:
    with pytest.raises(ValidationError):
        WhatsAppSettings.model_validate(
            {"phone_number_id": PHONE_ID, "api_base": "http://graph.example.com"}
        )
    with pytest.raises(ValidationError):
        WhatsAppSettings.model_validate({"phone_number_id": "not-digits"})
    with pytest.raises(ValidationError):
        WhatsAppSettings.model_validate(
            {"phone_number_id": PHONE_ID, "templates": {"offer": "Bad Name!"}}
        )
    settings = WhatsAppSettings(phone_number_id=PHONE_ID)
    assert settings.messages_url == f"https://graph.facebook.com/v21.0/{PHONE_ID}/messages"
    assert settings.access_token.member_id == SERVER_SECRETS_OWNER


def test_one_line() -> None:
    assert one_line("a\n\tb    c", 50) == "a b c"
    assert one_line("abcdefghij", 5) == "abcd…"
    with pytest.raises(ValueError, match="limit"):
        one_line("x", 0)


async def test_send_template_payload_and_token() -> None:
    graph = GraphFake()
    client = _client(graph, _settings(), _secrets())
    message_id = await client.send_template(
        "+1 555 0100 123", "snoozehire_alert", ["offer", "Offer from Acme\nTestbed", ""]
    )
    assert message_id == "wamid.TEST.1"
    sent = graph.requests[0]
    assert sent["phone_number_id"] == PHONE_ID
    assert sent["version"] == "v21.0"
    assert sent["to"] == "15550100123"
    assert sent["type"] == "template"
    template = sent["template"]
    assert isinstance(template, dict)
    assert template["name"] == "snoozehire_alert"
    assert template["language"] == {"code": "en_US"}
    params = template["components"][0]["parameters"]  # pyright: ignore[reportUnknownVariableType, reportIndexIssue]
    assert [p["text"] for p in params] == ["offer", "Offer from Acme Testbed", "-"]  # pyright: ignore[reportUnknownVariableType]
    assert graph.auth_headers == [f"Bearer {ACCESS_TOKEN}"]


async def test_send_text_reply() -> None:
    graph = GraphFake()
    client = _client(graph, _settings(), _secrets())
    await client.send_text("15550100123", "Paused.")
    assert graph.requests[0]["text"] == {"body": "Paused.", "preview_url": False}


async def test_api_error_carries_status_and_code_only() -> None:
    graph = GraphFake()
    client = _client(graph, _settings(), _secrets())
    with pytest.raises(WhatsAppError) as info:
        await client.send_text(FAILING_NUMBER, "hi")
    assert info.value.status_code == 400
    assert info.value.error_code == 131026
    assert "undeliverable" not in str(info.value)
    bad = _client(graph, _settings(), _secrets("wrong-token"))
    with pytest.raises(WhatsAppError) as auth_info:
        await bad.send_text("15550100123", "hi")
    assert auth_info.value.status_code == 401
    assert "wrong-token" not in str(auth_info.value)


async def test_missing_access_token_raises_secret_unavailable() -> None:
    client = _client(GraphFake(), _settings(), InMemorySecretStore())
    with pytest.raises(SecretUnavailable):
        await client.send_text("15550100123", "hi")


async def test_notifier_sends_template_to_registered_number() -> None:
    graph = GraphFake()
    settings = _settings(templates={"offer": "snoozehire_offer"})
    notifier = WhatsAppNotifier(
        client=_client(graph, settings, _secrets()), configs=_configs(), settings=settings
    )
    result = await notifier.notify(
        Notification(member_id="asha", kind=NotificationKind.OFFER, title="Offer from Acme Testbed")
    )
    assert result.delivered
    assert result.channel == "whatsapp"
    template = graph.requests[0]["template"]
    assert isinstance(template, dict)
    assert template["name"] == "snoozehire_offer"
    generic = await notifier.notify(
        Notification(
            member_id="asha", kind=NotificationKind.PARKED, title="Job parked", body="CAPTCHA"
        )
    )
    assert generic.delivered
    template = graph.requests[1]["template"]
    assert isinstance(template, dict)
    assert template["name"] == "snoozehire_alert"


async def test_notifier_respects_opt_in_and_enabled_flag() -> None:
    graph = GraphFake()
    notification = Notification(member_id="asha", kind=NotificationKind.OFFER, title="Offer")
    no_number = WhatsAppNotifier(
        client=_client(graph, _settings(), _secrets()), configs=_configs(None), settings=_settings()
    )
    assert (await no_number.notify(notification)).detail == "no_number"
    disabled_settings = _settings(enabled=False)
    disabled = WhatsAppNotifier(
        client=_client(graph, disabled_settings, _secrets()),
        configs=_configs(),
        settings=disabled_settings,
    )
    assert (await disabled.notify(notification)).detail == "whatsapp_disabled"
    assert graph.requests == []


async def test_notifier_reports_api_and_secret_errors() -> None:
    graph = GraphFake()
    failing = WhatsAppNotifier(
        client=_client(graph, _settings(), _secrets()),
        configs=_configs("+15550100666"),
        settings=_settings(),
    )
    result = await failing.notify(
        Notification(member_id="asha", kind=NotificationKind.OFFER, title="Offer")
    )
    assert not result.delivered
    assert result.detail == "api_error:400"
    unconfigured = WhatsAppNotifier(
        client=_client(graph, _settings(), InMemorySecretStore()),
        configs=_configs(),
        settings=_settings(),
    )
    result = await unconfigured.notify(
        Notification(member_id="asha", kind=NotificationKind.OFFER, title="Offer")
    )
    assert result.detail == "not_configured"


async def test_client_over_real_localhost_http() -> None:
    graph = GraphFake()
    with serve_on_localhost(graph.app) as base:
        async with WhatsAppCloudClient(_settings(base), _secrets()) as client:
            assert await client.send_text("15550100123", "hello over HTTP") == "wamid.TEST.1"
    assert graph.requests[0]["to"] == "15550100123"
