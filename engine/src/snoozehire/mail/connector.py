"""The Gmail IMAP/SMTP connector (M1, M3, M4, B4, BF4, O4, R1, ADR-0006).

:class:`ImapSmtpConnector` implements :class:`~snoozehire.contracts.connectors.MailConnector`.
The app password grants the whole mailbox, so the connector enforces the scoping itself:

* **OTP** (:meth:`fetch_otp`): only the request's sender domains (exact or subdomain),
  only senders whose From domain the receiving server authenticated (DMARC or aligned
  DKIM in the topmost trusted ``Authentication-Results``, :mod:`.authn`), only mail
  received in the window after the request, at most ``max_reads`` reads, each
  authorised by the :class:`~snoozehire.mail.gates.OtpReadGate` first. The code is
  returned as a :class:`SecretStr` for the engine to type; it is never logged.
* **Monitor** (:meth:`fetch_job_mail`): ``EXAMINE`` plus ``BODY.PEEK``, so nothing is
  ever marked read (M4).
* **Send** (:meth:`send`): deterministic Message-ID required, sent-log check before the
  SMTP transaction, ``pending`` written first (R1). A Message-ID already ``sent`` is a
  ``duplicate``; one still ``pending`` (an earlier attempt may or may not have gone out)
  is an *uncertain* ``failed`` result and is never resent. Caps, allowlist and
  suppression are the caller's policy check (outreach ``send_email``), as the contract
  says.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

from pydantic import SecretStr

from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.connectors import (
    ConnectorHealth,
    MailFilter,
    MailMessage,
    OtpRequest,
    OtpResult,
    OutgoingEmail,
    SecretRef,
    SecretStore,
    SendResult,
    deterministic_message_id,
)
from snoozehire.contracts.errors import MemberScopeViolation, SnoozeHireError
from snoozehire.contracts.policy import SideEffectOutcome
from snoozehire.contracts.tools import OtpKind, SendStatus

from .authn import from_domain_authenticated
from .gates import OtpReadGate
from .imap import FetchedMessage, ImapSession, MailTransportError, any_of, imap_date, quote
from .otp import (
    DEFAULT_READ_SCHEDULE,
    OtpReadSchedule,
    extract_code,
    extract_link,
    looks_like_account_alert,
    sender_named,
)
from .parse import address_domain, domain_matches, parse_raw
from .sent_log import InMemorySentLog, SentLog, SentRecord, SentState
from .settings import MailServerSettings
from .smtp import SmtpOutcome, SmtpTransport, StdlibSmtpTransport, build_email

__all__ = [
    "CONNECTOR_NAME",
    "UNCERTAIN_PREFIX",
    "Clock",
    "ImapSmtpConnector",
    "Sleeper",
    "send_outcome",
]

logger = logging.getLogger(__name__)

CONNECTOR_NAME = "gmail_imap"
UNCERTAIN_PREFIX = "uncertain:"
"""Prefix of :attr:`SendResult.detail` when a send may or may not have gone out."""

_OTP_CANDIDATES = 10
_SEARCH_SLACK = timedelta(days=1)

type Clock = Callable[[], datetime]
type Sleeper = Callable[[float], Awaitable[None]]


def send_outcome(result: SendResult) -> SideEffectOutcome:
    """Map a :class:`SendResult` to the :class:`SideEffectOutcome` the caller passes to
    :meth:`PolicyService.complete` (R1): sent or duplicate consume the key, a provable
    failure releases it, an uncertain send keeps it consumed."""
    if result.status in {SendStatus.SENT, SendStatus.DUPLICATE}:
        return SideEffectOutcome.DONE
    if result.status is SendStatus.FAILED and result.detail.startswith(UNCERTAIN_PREFIX):
        return SideEffectOutcome.UNCERTAIN
    return SideEffectOutcome.NOT_PERFORMED


def _received(item: FetchedMessage, message: MailMessage) -> datetime:
    # INTERNALDATE is set by the mail server on arrival; prefer it to the sender's Date.
    return item.internal_date or message.received_at


class ImapSmtpConnector:
    """A member's Gmail over IMAP/SMTP with an app password from the vault."""

    def __init__(
        self,
        member_id: MemberId,
        settings: MailServerSettings,
        secrets: SecretStore,
        otp_gate: OtpReadGate,
        *,
        sent_log: SentLog | None = None,
        smtp: SmtpTransport | None = None,
        member_dir: Path | None = None,
        read_schedule: OtpReadSchedule = DEFAULT_READ_SCHEDULE,
        clock_skew_seconds: float = 30.0,
        clock: Clock = utc_now,
        sleep: Sleeper = asyncio.sleep,
    ) -> None:
        self._member_id = member_id
        self._settings = settings
        self._secrets = secrets
        self._otp_gate = otp_gate
        self._sent_log: SentLog = sent_log if sent_log is not None else InMemorySentLog()
        self._smtp: SmtpTransport = smtp if smtp is not None else StdlibSmtpTransport()
        self._member_dir = member_dir
        self._schedule = read_schedule
        self._skew = timedelta(seconds=clock_skew_seconds)
        self._clock = clock
        self._sleep = sleep

    @property
    def name(self) -> str:
        """Connector name."""
        return CONNECTOR_NAME

    @property
    def settings(self) -> MailServerSettings:
        """The connection settings (no secrets)."""
        return self._settings

    def _check_member(self, member_id: str) -> None:
        if member_id != self._member_id:
            msg = "mail connector called for another member"
            raise MemberScopeViolation(msg)

    async def _password(self, name: str | None = None) -> SecretStr:
        ref = SecretRef(member_id=self._member_id, name=name or self._settings.app_password_secret)
        return await self._secrets.get(ref)

    # ------------------------------------------------------------------ OTP (B4, BF4)

    async def fetch_otp(self, request: OtpRequest) -> OtpResult:
        """Scoped OTP fetch: at most ``max_reads`` gated reads on the read schedule."""
        self._check_member(request.member_id)
        deadline = request.requested_at + timedelta(seconds=request.window_seconds)
        password: SecretStr | None = None
        reads = 0
        for index, offset in enumerate(self._schedule.offsets[: request.max_reads]):
            due = min(request.requested_at + timedelta(seconds=offset), deadline)
            wait = (due - self._clock()).total_seconds()
            if wait > 0:
                await self._sleep(wait)
            if reads and self._clock() > deadline:
                break
            try:
                await self._otp_gate.before_read(request, index)
            except SnoozeHireError as exc:
                if reads == 0:
                    raise
                logger.info("otp read %d refused by policy: %s", index + 1, exc.code)
                break
            reads += 1
            password = password or await self._password()
            try:
                hit = await asyncio.to_thread(self._otp_read, request, password, deadline)
            except MailTransportError as exc:
                logger.warning("otp read %d failed: %s", reads, exc.message)
                continue
            if hit is not None:
                message_id, value = hit
                secret = SecretStr(value)
                is_code = request.kind is OtpKind.CODE
                return OtpResult(
                    found=True,
                    code=secret if is_code else None,
                    link=None if is_code else secret,
                    reads_used=reads,
                    message_id=message_id,
                )
        return OtpResult(found=False, reads_used=reads)

    def _otp_read(
        self, request: OtpRequest, password: SecretStr, deadline: datetime
    ) -> tuple[str, str] | None:
        domains = [d.strip().lower() for d in request.sender_domains if d.strip()]
        names = [n.strip().lower() for n in request.sender_names if n.strip()]
        since = (request.requested_at - _SEARCH_SLACK).date()
        with ImapSession(self._settings, password) as imap:
            imap.examine(self._settings.inbox_folder)
            uids = imap.search(
                [
                    f"SINCE {imap_date(since)}",
                    any_of([f"FROM {quote(d)}" for d in [*domains, *names]]),
                ]
            )
            fetched = imap.fetch_full(uids[-_OTP_CANDIDATES:])
        earliest = request.requested_at - self._skew
        candidates: list[tuple[datetime, MailMessage]] = []
        for item in fetched:
            message = parse_raw(item.raw, internal_date=item.internal_date)
            received = _received(item, message)
            sender = address_domain(message.from_address)
            if not (any(domain_matches(sender, d) for d in domains) or sender_named(sender, names)):
                continue  # IMAP FROM is a substring match: re-check exactly
            if not (earliest <= received <= deadline):
                continue
            if not from_domain_authenticated(item.raw, sender, self._settings.otp_authserv_ids):
                # The From header is the sender's claim; without the server's DMARC or
                # aligned-DKIM pass it may be spoofed, so it never supplies an OTP (B4).
                logger.info("otp candidate skipped: the sender domain is not authenticated")
                continue
            if looks_like_account_alert(message):
                # A reset or sign-in alert code unlocks the account, never an application.
                logger.info("otp candidate skipped: an account reset or sign-in alert")
                continue
            candidates.append((received, message))
        for _, message in sorted(candidates, key=lambda c: c[0], reverse=True):
            value = (
                extract_code(message)
                if request.kind is OtpKind.CODE
                else extract_link(message, domains)
            )
            if value is not None:
                return message.message_id, value
        return None

    async def fetch_mail_from(self, address: str, *, since: datetime) -> list[MailMessage]:
        """Read-only fetch of the newest mail sent by exactly ``address`` since
        ``since``, kept only when the server authenticated the sender's domain: the
        member's texts a forwarder app mails here (B4). Engine use only, never a model."""
        password = await self._password()
        return await asyncio.to_thread(self._mail_from, address.strip().lower(), since, password)

    def _mail_from(self, address: str, since: datetime, password: SecretStr) -> list[MailMessage]:
        day = (since - _SEARCH_SLACK).date()
        with ImapSession(self._settings, password) as imap:
            imap.examine(self._settings.inbox_folder)
            uids = imap.search([f"SINCE {imap_date(day)}", f"FROM {quote(address)}"])
            fetched = imap.fetch_full(uids[-_OTP_CANDIDATES:])
        domain = address_domain(address)
        found: list[MailMessage] = []
        for item in fetched:
            message = parse_raw(item.raw, internal_date=item.internal_date)
            if message.from_address.strip().lower() != address:
                continue  # IMAP FROM is a substring match: re-check exactly
            if _received(item, message) < since - self._skew:
                continue
            if not from_domain_authenticated(item.raw, domain, self._settings.otp_authserv_ids):
                logger.info("forwarded text skipped: the sender is not authenticated")
                continue
            found.append(message)
        return found

    # ------------------------------------------------------------------ monitor (E3, M4)

    async def fetch_job_mail(self, mail_filter: MailFilter) -> list[MailMessage]:
        """Read-only fetch (``EXAMINE`` + ``BODY.PEEK``) of mail matching the filter,
        oldest first, at most ``max_messages`` (the newest ones)."""
        password = await self._password()
        return await asyncio.to_thread(self._fetch_job_mail, mail_filter, password)

    def _fetch_job_mail(self, mail_filter: MailFilter, password: SecretStr) -> list[MailMessage]:
        alternatives = [
            *(f"FROM {quote(a)}" for a in mail_filter.sender_addresses),
            *(f"FROM {quote(d)}" for d in mail_filter.sender_domains),
            *(f"SUBJECT {quote(k)}" for k in mail_filter.subject_keywords),
        ]
        terms = [f"SINCE {imap_date((mail_filter.since - _SEARCH_SLACK).date())}"]
        if alternatives:
            terms.append(any_of(alternatives))
        with ImapSession(self._settings, password) as imap:
            imap.examine(self._settings.monitor_folder)
            uids = imap.search(terms)
            headers = imap.fetch_headers(uids)
            wanted = [h for h in headers if _header_matches(h, mail_filter)]
            wanted.sort(key=lambda h: (_header_time(h), h.uid))
            wanted = wanted[-mail_filter.max_messages :]
            full = imap.fetch_full([h.uid for h in wanted])
        messages = [parse_raw(f.raw, internal_date=f.internal_date) for f in full]
        return sorted(messages, key=lambda m: m.received_at)

    # ------------------------------------------------------------------ send (O4, R1)

    async def send(self, message: OutgoingEmail) -> SendResult:
        """Send once, never twice (R1). Without any SMTP traffic, a Message-ID already
        ``sent`` in the sent log returns ``duplicate``, and one still ``pending`` (an
        earlier attempt lost its answer, so the mail may or may not have gone out)
        returns an uncertain ``failed`` result (:data:`UNCERTAIN_PREFIX`)."""
        self._check_member(message.member_id)
        expected = deterministic_message_id(
            message.idempotency_key, self._settings.message_id_domain
        )
        if message.message_id != expected or message.idempotency_key.member_id != self._member_id:
            return SendResult(
                status=SendStatus.REFUSED,
                message_id=message.message_id,
                detail="message_id must be deterministic_message_id(idempotency_key, domain)",
            )
        existing = await self._sent_log.get(self._member_id, message.message_id)
        if existing is not None and existing.state is SentState.SENT:
            return SendResult(
                status=SendStatus.DUPLICATE, message_id=message.message_id, detail="already sent"
            )
        if existing is not None and existing.state is SentState.PENDING:
            # Not a duplicate: nobody knows whether it went out, so the caller must keep
            # the key consumed and have it checked, never record it as delivered.
            return SendResult(
                status=SendStatus.FAILED,
                message_id=message.message_id,
                detail=f"{UNCERTAIN_PREFIX} a previous attempt may have sent it; not resending",
            )
        try:
            email = build_email(
                message, from_address=self._settings.from_address, member_dir=self._member_dir
            )
        except ValueError as exc:
            return SendResult(
                status=SendStatus.REFUSED, message_id=message.message_id, detail=str(exc)
            )
        sender = self._settings.sender_app_password_secret
        password = await self._password(sender) if sender else await self._password()
        await self._record(message, SentState.PENDING)
        result = await asyncio.to_thread(
            self._smtp.send, self._settings.for_sending(), password, email
        )
        return await self._finish(message, result.outcome, result.detail)

    async def _record(self, message: OutgoingEmail, state: SentState, detail: str = "") -> None:
        await self._sent_log.put(
            SentRecord(
                member_id=self._member_id,
                message_id=message.message_id,
                idempotency_key=message.idempotency_key.value,
                to=str(message.to),
                state=state,
                detail=detail,
            )
        )

    async def _finish(
        self, message: OutgoingEmail, outcome: SmtpOutcome, detail: str
    ) -> SendResult:
        if outcome is SmtpOutcome.SENT:
            await self._record(message, SentState.SENT)
            return SendResult(
                status=SendStatus.SENT, message_id=message.message_id, sent_at=self._clock()
            )
        if outcome is SmtpOutcome.NOT_SENT:
            await self._record(message, SentState.FAILED, detail)
            return SendResult(
                status=SendStatus.FAILED, message_id=message.message_id, detail=detail
            )
        # Uncertain: keep the pending record so no retry resends it.
        return SendResult(
            status=SendStatus.FAILED,
            message_id=message.message_id,
            detail=f"{UNCERTAIN_PREFIX} {detail}",
        )

    # ------------------------------------------------------------------ health (ON7)

    async def health(self) -> ConnectorHealth:
        """Check the IMAP login (EXAMINE the inbox) and the SMTP login."""
        try:
            password = await self._password()
        except SnoozeHireError as exc:
            return ConnectorHealth(name=self.name, ok=False, detail=f"app password: {exc.code}")
        try:
            await asyncio.to_thread(self._imap_check, password)
        except MailTransportError as exc:
            return ConnectorHealth(name=self.name, ok=False, detail=exc.message)
        smtp = await asyncio.to_thread(self._smtp.check, self._settings, password)
        if smtp.outcome is not SmtpOutcome.SENT:
            return ConnectorHealth(name=self.name, ok=False, detail=smtp.detail)
        return ConnectorHealth(name=self.name, ok=True, detail="imap and smtp login ok")

    def _imap_check(self, password: SecretStr) -> None:
        with ImapSession(self._settings, password) as imap:
            imap.examine(self._settings.inbox_folder)


# ---------------------------------------------------------------------- header filtering


def _parse_headers(item: FetchedMessage) -> EmailMessage:
    return message_from_bytes(item.raw, policy=policy.default)


def _header_time(item: FetchedMessage) -> datetime:
    if item.internal_date is not None:
        return item.internal_date
    raw = _parse_headers(item).get("Date")
    try:
        parsed = parsedate_to_datetime(str(raw)) if raw is not None else None
    except (TypeError, ValueError, IndexError):
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        return datetime.min.replace(tzinfo=utc_now().tzinfo)
    return parsed


def _matches_any(value: str, needles: Sequence[str]) -> bool:
    low = value.lower()
    return any(n.strip().lower() in low for n in needles if n.strip())


def _header_matches(item: FetchedMessage, mail_filter: MailFilter) -> bool:
    """Re-check the filter precisely on the headers (IMAP SINCE is date-only and FROM is
    a substring match)."""
    if _header_time(item) < mail_filter.since:
        return False
    headers = _parse_headers(item)
    _, sender = parseaddr(str(headers.get("From") or ""))
    sender = sender.lower()
    subject = str(headers.get("Subject") or "")
    if not (
        mail_filter.sender_addresses or mail_filter.sender_domains or mail_filter.subject_keywords
    ):
        return True
    if sender in {a.strip().lower() for a in mail_filter.sender_addresses}:
        return True
    domain = address_domain(sender)
    if any(domain_matches(domain, d) for d in mail_filter.sender_domains):
        return True
    return _matches_any(subject, mail_filter.subject_keywords)
