"""WhatsApp alerts through the official WhatsApp Business Cloud API (E6, ADR-0008).

Unofficial WhatsApp Web libraries are deliberately not used: they break WhatsApp's terms
and can get the member's number banned (E6).

* The admin registers one business number once (server-level settings and secrets below).
  Members opt in by adding their own number (``notify.whatsapp_number``).
* Alerts are **approved template messages**, needed outside the 24-hour service window.
  The default template ``snoozehire_alert`` takes three body parameters:
  ``{{1}}`` the alert kind, ``{{2}}`` the title and ``{{3}}`` a short detail, e.g.
  ``"SnoozeHire {{1}}: {{2}}. {{3}}"``. Per-kind templates can be configured.
* Replies to inbound commands (see :mod:`.whatsapp_webhook`) are plain text messages,
  which are allowed because the member messaged first (inside the service window).
* The access token is read from the vault per request and only ever placed in the
  ``Authorization`` header; errors carry the HTTP status and Meta's error code, never the
  response text or the token (SEC1).

Real sends are live-only (``pytest -m live``); tests point ``api_base`` at a local fake.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from types import TracebackType
from typing import Self, cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from snoozehire.contracts.connectors import SERVER_SECRETS_OWNER as _SERVER_SECRETS_OWNER
from snoozehire.contracts.connectors import (
    Notification,
    NotificationKind,
    NotifyResult,
    SecretRef,
    SecretStore,
)
from snoozehire.contracts.errors import SecretUnavailable

from .email_digest import MemberConfigs
from .text import one_line

__all__ = [
    "SERVER_SECRETS_OWNER",
    "WhatsAppCloudClient",
    "WhatsAppError",
    "WhatsAppNotifier",
    "WhatsAppSettings",
    "normalize_number",
]

SERVER_SECRETS_OWNER = _SERVER_SECRETS_OWNER
"""Vault owner of server-wide secrets (the business number's token, app secret, verify
token). It is not a member: no member route can read it (TM6)."""

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DIGITS = re.compile(r"\D+")


def _server_secret(name: str) -> SecretRef:
    return SecretRef(member_id=SERVER_SECRETS_OWNER, name=name)


def normalize_number(raw: str) -> str:
    """Return ``raw`` as E.164 with a leading ``+`` (``"91 98765-43210"`` ->
    ``"+919876543210"``). Meta sends ``from`` without the plus sign."""
    digits = _DIGITS.sub("", raw)
    return f"+{digits}" if digits else ""


class WhatsAppSettings(BaseModel):
    """Server-level WhatsApp Business settings (admin, once). No secret values here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    api_base: str = "https://graph.facebook.com"
    api_version: str = Field(default="v21.0", pattern=r"^v\d+\.\d+$")
    phone_number_id: str = Field(pattern=r"^\d{5,32}$")
    access_token: SecretRef = Field(default_factory=lambda: _server_secret("whatsapp/access_token"))
    app_secret: SecretRef = Field(default_factory=lambda: _server_secret("whatsapp/app_secret"))
    verify_token: SecretRef = Field(default_factory=lambda: _server_secret("whatsapp/verify_token"))
    default_template: str = Field(default="snoozehire_alert", pattern=r"^[a-z0-9_]{1,512}$")
    templates: dict[NotificationKind, str] = Field(default_factory=dict[NotificationKind, str])
    language: str = Field(default="en_US", pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    max_command_age_seconds: int = Field(default=3600, ge=60, le=86_400)

    @field_validator("api_base")
    @classmethod
    def _https_only(cls, value: str) -> str:
        parts = urlsplit(value)
        local = parts.scheme == "http" and (parts.hostname or "") in _LOCAL_HOSTS
        if parts.scheme != "https" and not local:
            msg = "api_base must use https (plain http only for a localhost test fake)"
            raise ValueError(msg)
        return value.rstrip("/")

    @field_validator("templates")
    @classmethod
    def _template_names(cls, value: dict[NotificationKind, str]) -> dict[NotificationKind, str]:
        bad = [name for name in value.values() if not re.fullmatch(r"[a-z0-9_]{1,512}", name)]
        if bad:
            msg = f"template names must be lower-case letters, digits and '_': {bad}"
            raise ValueError(msg)
        return value

    @property
    def messages_url(self) -> str:
        """The Graph API endpoint for sends from the business number."""
        return f"{self.api_base}/{self.api_version}/{self.phone_number_id}/messages"


class WhatsAppError(Exception):
    """The Cloud API refused a request. Carries only the status and Meta's error code."""

    def __init__(self, status_code: int, error_code: int | None = None) -> None:
        detail = f"WhatsApp API returned HTTP {status_code}"
        if error_code is not None:
            detail += f" (error {error_code})"
        super().__init__(detail)
        self.status_code = status_code
        self.error_code = error_code


def _as_dict(value: object) -> dict[str, object] | None:
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def _json(response: httpx.Response) -> object:
    try:
        data: object = response.json()
    except ValueError:
        return None
    return data


def _error_code(response: httpx.Response) -> int | None:
    error = _as_dict((_as_dict(_json(response)) or {}).get("error"))
    code = error.get("code") if error else None
    return code if isinstance(code, int) else None


def _message_id(response: httpx.Response) -> str:
    messages = (_as_dict(_json(response)) or {}).get("messages")
    if isinstance(messages, list) and messages:
        first = _as_dict(cast("list[object]", messages)[0])
        value = first.get("id") if first else None
        if isinstance(value, str):
            return value
    return ""


class WhatsAppCloudClient:
    """Minimal async client for the Cloud API ``/messages`` endpoint."""

    def __init__(
        self,
        settings: WhatsAppSettings,
        secrets: SecretStore,
        *,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._secrets = secrets
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=settings.timeout_seconds)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the HTTP client if this object created it."""
        if self._owns_http:
            await self._http.aclose()

    async def send_template(self, to: str, template: str, parameters: Sequence[str]) -> str:
        """Send an approved template message; returns the WhatsApp message ID."""
        body_params: list[JsonValue] = [
            {"type": "text", "text": one_line(p, 1000) or "-"} for p in parameters
        ]
        payload: dict[str, JsonValue] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": normalize_number(to).lstrip("+"),
            "type": "template",
            "template": {
                "name": template,
                "language": {"code": self._settings.language},
                "components": [{"type": "body", "parameters": body_params}],
            },
        }
        return await self._post(payload)

    async def send_text(self, to: str, body: str) -> str:
        """Send a plain text reply (only inside the 24-hour service window)."""
        payload: dict[str, JsonValue] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": normalize_number(to).lstrip("+"),
            "type": "text",
            "text": {"body": body[:4096], "preview_url": False},
        }
        return await self._post(payload)

    async def _post(self, payload: dict[str, JsonValue]) -> str:
        token = await self._secrets.get(self._settings.access_token)
        response = await self._http.post(
            self._settings.messages_url,
            json=payload,
            headers={"Authorization": f"Bearer {token.get_secret_value()}"},
            timeout=self._settings.timeout_seconds,
        )
        if response.status_code >= 400:
            raise WhatsAppError(response.status_code, _error_code(response))
        return _message_id(response)


_DEFAULT_DETAIL = "Open the SnoozeHire console for details."


class WhatsAppNotifier:
    """The ``whatsapp`` channel: one approved template message per alert (E6)."""

    def __init__(
        self, *, client: WhatsAppCloudClient, configs: MemberConfigs, settings: WhatsAppSettings
    ) -> None:
        self._client = client
        self._configs = configs
        self._settings = settings

    @property
    def name(self) -> str:
        """Channel name."""
        return "whatsapp"

    async def notify(self, notification: Notification) -> NotifyResult:
        """Send the alert to the member's registered number, if they opted in."""
        if not self._settings.enabled:
            return NotifyResult(channel=self.name, delivered=False, detail="whatsapp_disabled")
        config = await self._configs.load(notification.member_id)
        number = config.notify.whatsapp_number if config is not None else None
        if not number:
            return NotifyResult(channel=self.name, delivered=False, detail="no_number")
        template = self._settings.templates.get(notification.kind, self._settings.default_template)
        parameters = [
            notification.kind.value.replace("_", " "),
            one_line(notification.title, 200),
            one_line(notification.body, 500) if notification.body else _DEFAULT_DETAIL,
        ]
        try:
            await self._client.send_template(number, template, parameters)
        except WhatsAppError as exc:
            return NotifyResult(
                channel=self.name, delivered=False, detail=f"api_error:{exc.status_code}"
            )
        except SecretUnavailable:
            return NotifyResult(channel=self.name, delivered=False, detail="not_configured")
        return NotifyResult(channel=self.name, delivered=True, detail="sent")
