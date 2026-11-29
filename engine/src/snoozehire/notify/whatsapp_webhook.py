"""The WhatsApp webhook: verified, registered numbers only, fixed commands, no model
(E6, H7, SEC4, ADR-0007 control 7, ADR-0008).

This is the **only public endpoint** of a SnoozeHire server, exposed through Tailscale
Funnel on its own path. It is built as a tiny standalone ASGI app
(:func:`create_webhook_app`) so it can run on a separate port that Funnel points at:
then a Funnel request can never reach a console route, whatever headers it carries.

Checks, in order:

1. The body is at most ``max_body_bytes``.
2. ``X-Hub-Signature-256: sha256=<hex>`` is an HMAC-SHA256 of the **raw body** with the
   app secret, compared in constant time, *before* the JSON is parsed.
3. Only messages addressed to the configured business ``phone_number_id`` count.
4. Each message ID is handled once (Meta retries deliveries); stale messages are ignored.
5. The sender must be a registered member number; other senders get no reply and are
   audited by a hash of their number only (privacy).
6. The text must be exactly one of ``status``, ``pause``, ``resume``, ``stop`` (or
   ``help``). Parsing is a plain string match: no model ever sees inbound messages.

``pause`` pauses every module, ``resume`` lifts a pause, ``stop`` engages the member's
kill switch. ``resume`` never releases the kill switch: that takes the console, so a lost
phone cannot restart a stopped engine.
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol, cast, runtime_checkable

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.connectors import SecretStore
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.contracts.jobs import SUBMITTED_STATES, LifecycleState, OpportunityStore
from snoozehire.contracts.policy import (
    AuditEvent,
    AuditSink,
    ModuleName,
    PauseReason,
    PolicyService,
)

from .whatsapp import WhatsAppCloudClient, WhatsAppError, WhatsAppSettings, normalize_number

__all__ = [
    "HELP_TEXT",
    "WEBHOOK_PATH",
    "CommandAction",
    "CommandOutcome",
    "InMemoryRegisteredNumbers",
    "InMemorySeenMessages",
    "InboundCommand",
    "RegisteredNumbers",
    "SeenMessages",
    "WebhookPayload",
    "WhatsAppCommandHandler",
    "WhatsAppWebhook",
    "create_webhook_app",
    "parse_command",
    "sign_body",
    "verify_signature",
    "webhook_router",
]

WEBHOOK_PATH = "/webhooks/whatsapp"
"""The single path Tailscale Funnel exposes (ADR-0008)."""

HELP_TEXT = (
    "SnoozeHire commands: status (what is running), pause (pause everything), "
    "resume (lift the pause), stop (kill switch; release it in the console)."
)

_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


class InboundCommand(StrEnum):
    """The fixed command set (ADR-0008)."""

    STATUS = "status"
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    HELP = "help"


def parse_command(text: str) -> InboundCommand | None:
    """Return the command when ``text`` is exactly one command word (case and surrounding
    spaces or a trailing ``.``/``!`` ignored), else None. No fuzzy matching, no model."""
    word = text.strip().lower().rstrip(".!").strip()
    try:
        return InboundCommand(word)
    except ValueError:
        return None


def sign_body(secret: bytes, body: bytes) -> str:
    """The ``X-Hub-Signature-256`` value Meta sends for ``body``."""
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


def verify_signature(secret: bytes, body: bytes, header: str | None) -> bool:
    """Constant-time check of ``X-Hub-Signature-256`` over the raw body."""
    if not secret or not header or not header.startswith("sha256="):
        return False
    return hmac.compare_digest(sign_body(secret, body), header.strip().lower())


# --------------------------------------------------------------------------- payload models
# Meta adds fields over time, so inbound models ignore unknown keys (unlike contracts).


class _Inbound(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class InboundText(_Inbound):
    """``messages[].text``."""

    body: str = ""


class InboundMessage(_Inbound):
    """One inbound message."""

    sender: str = Field(alias="from")
    id: str = Field(min_length=1, max_length=256)
    timestamp: str | None = None
    type: str = ""
    text: InboundText | None = None

    def sent_at(self) -> datetime | None:
        """The message time, when Meta supplied a valid Unix timestamp."""
        if self.timestamp is None or not self.timestamp.isdigit():
            return None
        return datetime.fromtimestamp(int(self.timestamp), tz=UTC)


class InboundMetadata(_Inbound):
    """``value.metadata``."""

    phone_number_id: str | None = None


class InboundValue(_Inbound):
    """``changes[].value``; delivery ``statuses`` are ignored."""

    metadata: InboundMetadata | None = None
    messages: list[InboundMessage] = Field(default_factory=list[InboundMessage])


class InboundChange(_Inbound):
    """``entry[].changes[]``."""

    field: str = ""
    value: InboundValue = Field(default_factory=InboundValue)


class InboundEntry(_Inbound):
    """``entry[]``."""

    changes: list[InboundChange] = Field(default_factory=list[InboundChange])


class WebhookPayload(_Inbound):
    """A Cloud API webhook delivery."""

    object: str = ""
    entry: list[InboundEntry] = Field(default_factory=list[InboundEntry])

    def messages_for(self, phone_number_id: str) -> list[InboundMessage]:
        """Messages addressed to our business number only."""
        found: list[InboundMessage] = []
        for entry in self.entry:
            for change in entry.changes:
                metadata = change.value.metadata
                if change.field != "messages" or metadata is None:
                    continue
                if metadata.phone_number_id != phone_number_id:
                    continue
                found.extend(change.value.messages)
        return found


# --------------------------------------------------------------------------- ports


@runtime_checkable
class RegisteredNumbers(Protocol):
    """Maps a member's registered WhatsApp number to the member (ADR-0008)."""

    async def member_for(self, number: str) -> MemberId | None:
        """Return the member whose registered E.164 number is ``number``, or None."""
        ...


class InMemoryRegisteredNumbers:
    """A :class:`RegisteredNumbers` backed by a dict (numbers normalised to E.164). Two
    spellings of one number mapped to different members make it ambiguous: unregistered."""

    def __init__(self, numbers: dict[str, MemberId] | None = None) -> None:
        owners: dict[str, set[MemberId]] = {}
        for raw, member_id in (numbers or {}).items():
            owners.setdefault(normalize_number(raw), set()).add(member_id)
        self._numbers = {k: next(iter(v)) for k, v in owners.items() if len(v) == 1}

    async def member_for(self, number: str) -> MemberId | None:
        """Look ``number`` up after normalising it."""
        return self._numbers.get(normalize_number(number))


@runtime_checkable
class SeenMessages(Protocol):
    """Remembers handled message IDs so Meta's retries run a command once."""

    async def first_time(self, message_id: str) -> bool:
        """True (and remember it) the first time ``message_id`` is seen."""
        ...


class InMemorySeenMessages:
    """A bounded in-memory :class:`SeenMessages`."""

    def __init__(self, capacity: int = 10_000) -> None:
        self._order: collections.deque[str] = collections.deque()
        self._seen: set[str] = set()
        self._capacity = capacity

    async def first_time(self, message_id: str) -> bool:
        """Record ``message_id``; False when it was already recorded."""
        if message_id in self._seen:
            return False
        self._seen.add(message_id)
        self._order.append(message_id)
        if len(self._order) > self._capacity:
            self._seen.discard(self._order.popleft())
        return True


# --------------------------------------------------------------------------- commands


class CommandAction(StrEnum):
    """What happened to one inbound message."""

    EXECUTED = "executed"
    UNKNOWN_COMMAND = "unknown_command"
    UNREGISTERED = "unregistered"
    DUPLICATE = "duplicate"
    STALE = "stale"
    NOT_TEXT = "not_text"


class CommandOutcome(BaseModel):
    """The result of one inbound message, for tests and the audit log."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    message_id: str
    action: CommandAction
    member_id: MemberId | None = None
    command: InboundCommand | None = None
    reply_sent: bool = False


def _sender_hash(number: str) -> str:
    return hashlib.sha256(normalize_number(number).encode("utf-8")).hexdigest()[:16]


class WhatsAppCommandHandler:
    """Runs the fixed commands through the policy layer and replies (H7, ADR-0008)."""

    def __init__(
        self,
        *,
        policy: PolicyService,
        store: OpportunityStore,
        audit: AuditSink,
        numbers: RegisteredNumbers,
        seen: SeenMessages,
        replies: WhatsAppCloudClient | None = None,
        max_age_seconds: int = 3600,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._policy = policy
        self._store = store
        self._audit = audit
        self._numbers = numbers
        self._seen = seen
        self._replies = replies
        self._max_age = timedelta(seconds=max_age_seconds)
        self._clock = clock

    async def handle(
        self, payload: WebhookPayload, *, phone_number_id: str, max_messages: int = 20
    ) -> list[CommandOutcome]:
        """Handle every message in ``payload`` addressed to ``phone_number_id``."""
        outcomes: list[CommandOutcome] = []
        for message in payload.messages_for(phone_number_id)[:max_messages]:
            outcomes.append(await self._handle_one(message))
        return outcomes

    async def _handle_one(self, message: InboundMessage) -> CommandOutcome:
        if not await self._seen.first_time(message.id):
            return CommandOutcome(message_id=message.id, action=CommandAction.DUPLICATE)
        member_id = await self._numbers.member_for(message.sender)
        if member_id is None:
            await self._record(None, "unregistered", message, sender=_sender_hash(message.sender))
            return CommandOutcome(message_id=message.id, action=CommandAction.UNREGISTERED)
        sent_at = message.sent_at()
        if sent_at is not None and self._clock() - sent_at > self._max_age:
            await self._record(member_id, "stale", message)
            return CommandOutcome(
                message_id=message.id, action=CommandAction.STALE, member_id=member_id
            )
        if message.type != "text" or message.text is None:
            await self._record(member_id, "not_text", message)
            reply = await self._reply(message.sender, HELP_TEXT)
            return CommandOutcome(
                message_id=message.id,
                action=CommandAction.NOT_TEXT,
                member_id=member_id,
                reply_sent=reply,
            )
        command = parse_command(message.text.body)
        if command is None:
            await self._record(member_id, "unknown_command", message)
            reply = await self._reply(message.sender, HELP_TEXT)
            return CommandOutcome(
                message_id=message.id,
                action=CommandAction.UNKNOWN_COMMAND,
                member_id=member_id,
                reply_sent=reply,
            )
        text = await self.execute(member_id, command)
        await self._record(member_id, "executed", message, command=command)
        reply = await self._reply(message.sender, text)
        return CommandOutcome(
            message_id=message.id,
            action=CommandAction.EXECUTED,
            member_id=member_id,
            command=command,
            reply_sent=reply,
        )

    async def execute(self, member_id: MemberId, command: InboundCommand) -> str:
        """Run ``command`` for ``member_id`` and return the reply text."""
        actor = f"member:{member_id}"
        if command is InboundCommand.PAUSE:
            await self._policy.pause(member_id, None, PauseReason.MANUAL, "paused over WhatsApp")
            return "Paused. Nothing new will start until you send 'resume'."
        if command is InboundCommand.RESUME:
            await self._policy.resume(member_id, None)
            if await self._policy.kill_switch.is_engaged(member_id):
                return (
                    "Pause lifted, but the kill switch is still on. "
                    "Release it in the SnoozeHire console."
                )
            return "Resumed. Scheduled runs continue in your run window."
        if command is InboundCommand.STOP:
            await self._policy.kill_switch.engage(
                member_id=member_id, reason="stop over WhatsApp", actor=actor
            )
            return "Kill switch engaged: everything is stopped. Release it in the console."
        if command is InboundCommand.HELP:
            return HELP_TEXT
        return await self.status_text(member_id)

    async def status_text(self, member_id: MemberId) -> str:
        """A short status line: switch, pauses and a few counts (the member's own data)."""
        if await self._policy.kill_switch.is_engaged(member_id):
            state = "STOPPED (kill switch on)"
        else:
            paused = [m.value for m in ModuleName if await self._policy.paused_reason(member_id, m)]
            state = f"paused: {', '.join(paused)}" if paused else "running"
        opportunities = await self._store.list_for_member(member_id, limit=5000)
        applied = sum(1 for o in opportunities if o.applied_at is not None)
        submitted = sum(1 for o in opportunities if o.state in SUBMITTED_STATES)
        interviews = sum(1 for o in opportunities if o.state is LifecycleState.INTERVIEW)
        attention = sum(
            1 for o in opportunities if o.is_parked or o.state is LifecycleState.UNKNOWN
        )
        return (
            f"SnoozeHire is {state}. Applied: {applied} ({submitted} awaiting a reply). "
            f"Interviews: {interviews}. Needs attention: {attention}."
        )

    async def _reply(self, to: str, text: str) -> bool:
        if self._replies is None:
            return False
        try:
            await self._replies.send_text(to, text)
        except (WhatsAppError, SecretUnavailable):
            return False
        return True

    async def _record(
        self,
        member_id: MemberId | None,
        outcome: str,
        message: InboundMessage,
        *,
        command: InboundCommand | None = None,
        sender: str | None = None,
    ) -> None:
        details: dict[str, JsonValue] = {"message_id": message.id, "type": message.type}
        if sender is not None:
            details["sender_sha256"] = sender
        await self._audit.record(
            AuditEvent(
                member_id=member_id,
                actor=f"member:{member_id}" if member_id else "whatsapp:unregistered",
                action="whatsapp.command",
                target=command.value if command else "",
                outcome=outcome,
                details=details,
            )
        )


# --------------------------------------------------------------------------- HTTP


class WhatsAppWebhook:
    """Signature and subscription checks in front of :class:`WhatsAppCommandHandler`."""

    def __init__(
        self,
        *,
        settings: WhatsAppSettings,
        secrets: SecretStore,
        handler: WhatsAppCommandHandler,
        max_body_bytes: int = 256 * 1024,
    ) -> None:
        self.settings = settings
        self._secrets = secrets
        self._handler = handler
        self.max_body_bytes = max_body_bytes

    async def verify_subscription(
        self, mode: str | None, token: str | None, challenge: str | None
    ) -> str | None:
        """Meta's GET handshake: return the challenge when the verify token matches."""
        if mode != "subscribe" or not token or not challenge:
            return None
        if not _CHALLENGE.fullmatch(challenge):
            return None
        try:
            expected = await self._secrets.get(self.settings.verify_token)
        except SecretUnavailable:
            return None
        if not hmac.compare_digest(token.encode("utf-8"), expected.get_secret_value().encode()):
            return None
        return challenge

    async def receive(self, body: bytes, signature: str | None) -> tuple[int, list[CommandOutcome]]:
        """Verify and handle one POST; returns ``(http_status, outcomes)``."""
        if len(body) > self.max_body_bytes:
            return 413, []
        try:
            secret = await self._secrets.get(self.settings.app_secret)
        except SecretUnavailable:
            return 503, []
        if not verify_signature(secret.get_secret_value().encode("utf-8"), body, signature):
            return 401, []
        if not self.settings.enabled:
            return 200, []
        try:
            payload = WebhookPayload.model_validate(json.loads(body))
        except (ValueError, ValidationError):
            return 400, []
        outcomes = await self._handler.handle(
            payload, phone_number_id=self.settings.phone_number_id
        )
        return 200, outcomes


def _webhook(request: Request) -> WhatsAppWebhook:
    return cast("WhatsAppWebhook", request.app.state.whatsapp_webhook)


webhook_router = APIRouter()
"""Routes for :data:`WEBHOOK_PATH`; the app must set ``state.whatsapp_webhook``."""


@webhook_router.get(WEBHOOK_PATH, include_in_schema=False)
async def _subscribe(request: Request) -> Response:
    params = request.query_params
    challenge = await _webhook(request).verify_subscription(
        params.get("hub.mode"), params.get("hub.verify_token"), params.get("hub.challenge")
    )
    if challenge is None:
        return PlainTextResponse("forbidden", status_code=403)
    return PlainTextResponse(challenge)


@webhook_router.post(WEBHOOK_PATH, include_in_schema=False)
async def _receive(request: Request) -> Response:
    webhook = _webhook(request)
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > webhook.max_body_bytes:
        return JSONResponse({"ok": False}, status_code=413)
    body = await request.body()
    status, outcomes = await webhook.receive(body, request.headers.get("x-hub-signature-256"))
    return JSONResponse({"ok": status == 200, "handled": len(outcomes)}, status_code=status)


def create_webhook_app(webhook: WhatsAppWebhook) -> FastAPI:
    """A standalone app serving only :data:`WEBHOOK_PATH` (run it on the Funnel port)."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.whatsapp_webhook = webhook
    app.include_router(webhook_router)
    return app
