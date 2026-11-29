"""The gated browser session: the only way the engine, adapters and model runs touch a
page (ADR-0005, R1, S3, SEC1, BF2-BF5, S1, S7).

:class:`GatedSession` implements :class:`~snoozehire.contracts.adapters.ApplySession`:

* **Domain pinning.** Top-level navigations (``goto``, clicks, redirects, popups) are
  routed through the pin; off-domain ones are aborted. Typing is refused on pages and
  frames outside the pin. With ``live`` off, no non-loopback host is reachable at all.
* **Submit gate.** ``act`` refuses submit-like controls (see :mod:`.classify`) and never
  sends Enter in a single-line field; there is no key-press or script action. While the
  gate is closed, known ATS submission endpoints are aborted (:mod:`.interception`).
  ``submit_application`` is the only way to press Submit, after the kill switch, tracker
  re-check (A7), ATS-loop, evidence (BF3), idempotency and cap checks.
* **BF2 backstop** after every ``act``: a newly detected confirmation marks the
  opportunity ``submitted_unplanned`` and consumes its idempotency key.
* **Walls.** CAPTCHA and bot walls raise :class:`~snoozehire.contracts.errors.Blocked`
  (park, BF5); an expired sign-in parks with "sign in again"; a LinkedIn warning pauses
  every module (S7).
* **LinkedIn budget.** Every LinkedIn navigation and action is charged and paced (S1).
* **Secrets.** ``fill_credential`` and ``fill_otp`` type secrets inside the engine; they
  never appear in outputs, logs, traces or evidence (SEC1, B4).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from playwright.async_api import (
    BrowserContext,
    Download,
    ElementHandle,
    Frame,
    Locator,
    Page,
    Request,
    Response,
    Route,
)
from playwright.async_api import Error as PlaywrightError
from pydantic import SecretStr

from snoozehire.contracts.adapters import ApplyJob, ApplyStatus
from snoozehire.contracts.connectors import MailConnector, OtpRequest, PortalAccount, SecretStore
from snoozehire.contracts.errors import (
    AdapterError,
    AutonomyDisabled,
    BudgetExceeded,
    DomainNotAllowed,
    FailureKind,
    GateRefusalCode,
    IdempotencyConflict,
    KillSwitchEngaged,
    ModulePaused,
    Parked,
    PolicyRefused,
    SecretUnavailable,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import ParkReason, normalize_company
from snoozehire.contracts.policy import (
    Authorization,
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PolicyRefusal,
    PolicyService,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    ActOutput,
    CredentialField,
    EvidenceKind,
    EvidenceRef,
    ExtractInput,
    ExtractOutput,
    FillCredentialInput,
    FillOtpInput,
    FillOtpOutput,
    FillOtpStatus,
    ObserveInput,
    ObserveOutput,
    OtpKind,
    SnapshotNode,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
    ToolOk,
    UploadArtifact,
)

from .classify import ElementFacts, classify_control, is_review_step
from .confirm import Confirmation, detect_confirmation
from .evidence import EvidenceStore, TraceEntry
from .extract import extract_fields
from .hosts import HostPin, host_matches, host_of, pins_for_job
from .interception import is_submission_request
from .linkedin import LinkedInMeter, is_linkedin_host
from .services import AccountLookup, ApplyEvents, AtsGate
from .settings import BrowserSettings
from .snapshot import (
    COLLECT_JS,
    FACTS_JS,
    PAGE_JS,
    PageState,
    facts_from_js,
    page_state_from_js,
    raw_nodes_from_js,
)
from .walls import detect_wall, raise_for_wall

__all__ = ["GatedSession", "SessionDeps", "policy_refusal_code"]

_log = logging.getLogger(__name__)

_REF = re.compile(r"^e\d+$")
_SELECTOR_PREFIXES = ("css=", "role=", "text=")
_CLICK_LIKE = frozenset({ActAction.CLICK, ActAction.CHECK, ActAction.UNCHECK})
"""Actions that can end in a click, so the submit gate classifies their target."""
_TYPING = frozenset({ActAction.TYPE, ActAction.SELECT, ActAction.UPLOAD})
_OTP_MASK = "input[autocomplete='one-time-code']"
_INVALID_FIELDS_JS = """(e) => {
  const c = e.closest('button,input') || e;
  const f = c.form || e.closest('form');
  if (!f || c.formNoValidate || f.noValidate) return [];
  return [...f.elements].filter((x) => x.willValidate && !x.checkValidity())
    .map((x) => (x.labels && x.labels[0] ? x.labels[0].innerText : (x.name || x.id || x.type))
      .replace(/\\s+/g, ' ').trim().slice(0, 60));
}"""
"""Names of the fields that would make the browser block the submit (HTML5 validation)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def policy_refusal_code(exc: SnoozeHireError) -> str:
    """Map a policy exception to the refusal string of ``SubmitApplicationOutput``."""
    if isinstance(exc, KillSwitchEngaged):
        return PolicyRefusal.KILL_SWITCH.value
    if isinstance(exc, ModulePaused):
        return PolicyRefusal.PAUSED.value
    if isinstance(exc, AutonomyDisabled):
        return PolicyRefusal.AUTONOMY_OFF.value
    if isinstance(exc, IdempotencyConflict):
        return PolicyRefusal.DUPLICATE.value
    if isinstance(exc, PolicyRefused):
        return exc.refusal.value
    if isinstance(exc, BudgetExceeded):
        return PolicyRefusal.CAP_REACHED.value
    return exc.code


@dataclass(slots=True)
class SessionDeps:
    """Everything a :class:`GatedSession` needs besides the page and the job."""

    policy: PolicyService
    evidence: EvidenceStore
    ats_gate: AtsGate
    settings: BrowserSettings = field(default_factory=BrowserSettings)
    events: ApplyEvents | None = None
    mail: MailConnector | None = None
    secrets: SecretStore | None = None
    accounts: AccountLookup | None = None
    linkedin: LinkedInMeter | None = None
    otp_sender_domains: tuple[str, ...] = ()
    module: ModuleName = ModuleName.APPLY
    clock: Callable[[], datetime] = _utc_now


@dataclass(slots=True)
class _Ref:
    handle: ElementHandle
    frame: Frame


class _Refused(Exception):
    """Internal: the gate refused an act (turned into an ActOutput)."""

    def __init__(self, code: GateRefusalCode, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


class GatedSession:
    """The gated :class:`~snoozehire.contracts.adapters.ApplySession` for one job."""

    def __init__(self, context: BrowserContext, page: Page, job: ApplyJob, deps: SessionDeps):
        self._context = context
        self._page = page
        self._job = job
        self._deps = deps
        settings = deps.settings
        self._settings = settings
        self._pin = HostPin(
            pins_for_job(
                apply_url=job.apply_url,
                allowed_hosts=job.allowed_hosts,
                portal=job.portal,
                pin_all_known=settings.pin_all_known_ats_hosts,
                extra_known=settings.extra_known_hosts,
            ),
            live=settings.live,
        )
        self._endpoints = tuple(
            re.compile(p, re.IGNORECASE) for p in settings.extra_submission_endpoints
        )
        self._lock = asyncio.Lock()
        self._pages: set[Page] = {page}
        self._popups: list[Page] = []
        self._refs: dict[str, _Ref] = {}
        self._gate_open = False
        self._blocked_navigations: list[str] = []
        self._blocked_submissions: list[str] = []
        self._status: ApplyStatus | None = None
        self._secret_values: set[str] = set()
        self._mask_selectors: set[str] = set()
        self._otp_reads: dict[str, int] = {}
        self._form_seen_at: dict[str, datetime] = {}
        self._noop_key: tuple[str, ...] | None = None
        self._noop_repeats = 0
        self._last_status: int | None = None
        self._evidence_fp: dict[EvidenceKind, str] = {}
        self._baseline_conf = False
        self._closed = False
        self._tasks: set[asyncio.Future[None]] = set()
        self.trace: list[TraceEntry] = []
        """The masked step trace of this session (BF3, X6)."""

    # ------------------------------------------------------------------ lifecycle

    @classmethod
    async def open(cls, context: BrowserContext, job: ApplyJob, deps: SessionDeps) -> GatedSession:
        """Open a new page in ``context`` for ``job`` and install the gate."""
        page = await context.new_page()
        session = cls(context, page, job, deps)
        await session._install()
        return session

    async def _install(self) -> None:
        self._page.set_default_timeout(self._settings.action_timeout_ms)
        self._page.set_default_navigation_timeout(self._settings.navigation_timeout_ms)
        await self._context.route("**/*", self._route)
        self._page.on("popup", self._on_popup)
        self._page.on("response", self._on_response)
        self._page.on("download", self._on_download)

    async def close(self) -> None:
        """Remove the gate's routes and close this session's pages."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(PlaywrightError):
            await self._context.unroute("**/*", self._route)
        for page in list(self._pages):
            with contextlib.suppress(PlaywrightError):
                await page.close()

    # ------------------------------------------------------------------ properties

    @property
    def member_id(self) -> str:
        """The member this session belongs to (TM9)."""
        return self._job.member_id

    @property
    def opportunity_id(self) -> str:
        """The opportunity this session works on."""
        return self._job.opportunity_id

    @property
    def job(self) -> ApplyJob:
        """The job this session is pinned to."""
        return self._job

    @property
    def pin(self) -> HostPin:
        """The pinned hosts (ADR-0005)."""
        return self._pin

    @property
    def submit_status(self) -> ApplyStatus | None:
        """``submitted``, ``submitted_unplanned`` or ``unknown`` once Submit happened."""
        return self._status

    @property
    def evidence(self) -> list[EvidenceRef]:
        """Evidence captured so far."""
        return list(self._deps.evidence.refs)

    @property
    def page(self) -> Page:
        """The current page (engine-internal use and tests only)."""
        return self._page

    # ------------------------------------------------------------------ routing

    async def _owns(self, request: Request) -> bool:
        try:
            page = request.frame.page
        except PlaywrightError:
            return False
        if page in self._pages:
            return True
        try:
            opener = await page.opener()
        except PlaywrightError:
            return False
        if opener is not None and opener in self._pages:
            self._pages.add(page)
            return True
        return False

    async def _route(self, route: Route, request: Request) -> None:
        url = request.url
        try:
            if not await self._owns(request):
                await route.fallback()
                return
            try:
                top = request.is_navigation_request() and request.frame.parent_frame is None
            except PlaywrightError:
                top = False
            scheme = urlsplit(url).scheme.lower()
            # "aborted" cancels a navigation without replacing the page by an error page.
            code = "aborted" if top else "blockedbyclient"
            if top and not self._pin.allows_url(url):
                self._blocked_navigations.append(url[:300])
                _log.info("blocked off-domain navigation to %s", host_of(url))
                await route.abort(code)
                return
            if scheme in {"http", "https"} and not self._pin.reachable(host_of(url)):
                await route.abort(code)
                return
            if not self._gate_open and is_submission_request(request.method, url, self._endpoints):
                self._blocked_submissions.append(url[:300])
                _log.info("blocked submission request to %s (gate closed)", host_of(url))
                await route.abort(code)
                return
            await route.continue_()
        except PlaywrightError:
            return

    def _on_download(self, download: Download) -> None:
        """Never keep a file a page pushes (S4: never install software from a page)."""
        _log.info("cancelled a download from %s", host_of(download.url))
        task = asyncio.ensure_future(download.cancel())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_popup(self, popup: Page) -> None:
        self._pages.add(popup)
        self._popups.append(popup)

    def _on_response(self, response: Response) -> None:
        try:
            request = response.request
            if request.is_navigation_request() and request.frame == self._page.main_frame:
                self._last_status = response.status
        except PlaywrightError:
            return

    async def _adopt_popups(self) -> bool:
        switched = False
        while self._popups:
            popup = self._popups.pop(0)
            with contextlib.suppress(PlaywrightError):
                await popup.wait_for_load_state(
                    "domcontentloaded", timeout=self._settings.settle_timeout_ms
                )
            if (
                not popup.is_closed()
                and self._pin.allows_url(popup.url)
                and popup.url != "about:blank"
            ):
                self._page = popup
                popup.on("popup", self._on_popup)
                popup.on("response", self._on_response)
                popup.on("download", self._on_download)
                switched = True
            else:
                with contextlib.suppress(PlaywrightError):
                    await popup.close()
        return switched

    # ------------------------------------------------------------------ helpers

    async def _guard(self) -> None:
        policy = self._deps.policy
        if await policy.kill_switch.is_engaged(self.member_id):
            raise KillSwitchEngaged("browser session stopped")
        reason = await policy.paused_reason(self.member_id, self._deps.module)
        if reason is not None:
            raise ModulePaused(self._deps.module.value, reason.value)

    async def _state(self) -> PageState:
        for attempt in range(3):
            try:
                raw: object = await self._page.evaluate(PAGE_JS, self._settings.max_text_chars)
                return page_state_from_js(raw)
            except PlaywrightError:
                if attempt == 2:
                    raise
                await self._settle()
        msg = "unreachable"
        raise AssertionError(msg)

    async def _settle(self) -> None:
        timeout = self._settings.settle_timeout_ms
        with contextlib.suppress(PlaywrightError):
            await self._page.wait_for_load_state("domcontentloaded", timeout=timeout)
        with contextlib.suppress(PlaywrightError):
            await self._page.wait_for_load_state("networkidle", timeout=min(timeout, 1_500))

    def _is_linkedin(self, url: str) -> bool:
        return is_linkedin_host(host_of(url), self._settings.linkedin_hosts)

    async def _charge_linkedin(self, url: str, what: str) -> None:
        meter = self._deps.linkedin
        if meter is not None and self._is_linkedin(url):
            await meter.spend(self._deps.module, what=what)

    async def _check_walls(self, state: PageState, *, status: int | None = None) -> None:
        linkedin = self._is_linkedin(state.url)
        signal = detect_wall(
            state.url, state.text, status=status, markers=state.markers, linkedin=linkedin
        )
        if signal is None:
            return
        self._trace("wall", detail=f"{signal.kind.value}: {signal.detail}", url=state.url)
        meter = self._deps.linkedin
        try:
            if signal.kind.value == "account_warning" and linkedin and meter is not None:
                await meter.report_warning(signal.detail)
            raise_for_wall(signal, source=host_of(state.url) or "portal")
        except Parked as exc:
            if self._deps.events is not None:
                await self._deps.events.parked(self._job, exc.info)
            raise

    def _trace(
        self,
        action: str,
        *,
        target: str = "",
        facts: ElementFacts | None = None,
        value_hint: str = "",
        url: str = "",
        outcome: str = "ok",
        detail: str = "",
    ) -> None:
        self.trace.append(
            TraceEntry(
                at=self._deps.clock().isoformat(),
                action=action,
                target=target,
                selector=facts.stable_selector if facts else "",
                label=facts.name[:200] if facts else "",
                value_hint=value_hint,
                url=(url or self._page.url)[:500],
                outcome=outcome,
                detail=detail[:300],
            )
        )

    def _form_key(self, url: str) -> str:
        parts = urlsplit(url)
        return f"{(parts.hostname or '').lower()}{parts.path}"

    def _note_form(self, url: str) -> None:
        self._form_seen_at.setdefault(self._form_key(url), self._deps.clock())

    async def _resolve(self, target: str) -> tuple[ElementHandle, Frame] | None:
        if _REF.fullmatch(target):
            ref = self._refs.get(target)
            if ref is None:
                return None
            try:
                connected = await ref.handle.evaluate("e => e.isConnected")
            except PlaywrightError:
                return None
            return (ref.handle, ref.frame) if connected else None
        if not target.startswith(_SELECTOR_PREFIXES):
            return None
        try:
            handle = await self._page.locator(target).first.element_handle(
                timeout=self._settings.action_timeout_ms
            )
        except PlaywrightError:
            return None
        return handle, self._page.main_frame

    async def _facts(self, handle: ElementHandle) -> ElementFacts:
        raw: object = await handle.evaluate(FACTS_JS)
        return facts_from_js(raw)

    def _refuse(self, code: GateRefusalCode, detail: str) -> ActOutput:
        self._trace("refused", outcome=code.value, detail=detail)
        return ActOutput(
            ok=False, refused=code, detail=detail, url=self._page.url, page_changed=False
        )

    def _mask_locators(self) -> list[Locator]:
        selectors = {"input[type=password]", _OTP_MASK, *self._mask_selectors}
        return [self._page.locator(s) for s in sorted(selectors)]

    # ------------------------------------------------------------------ ApplySession

    async def current_url(self) -> str:
        """The page URL now."""
        return self._page.url

    async def html(self) -> str:
        """The current page HTML (untrusted, S3)."""
        return await self._page.content()

    async def goto(self, url: str) -> None:
        """Navigate within the pin; raises DomainNotAllowed, Blocked, Parked (ADR-0005)."""
        async with self._lock:
            await self._guard()
            self._pin.check_navigation(url)
            await self._charge_linkedin(url, "goto")
            self._last_status = None
            before = len(self._blocked_navigations)
            try:
                response = await self._page.goto(url, wait_until="domcontentloaded")
            except PlaywrightError as exc:
                if len(self._blocked_navigations) > before:
                    raise DomainNotAllowed(host_of(self._blocked_navigations[-1])) from exc
                raise AdapterError(
                    "browser", FailureKind.RETRIABLE, f"navigation failed: {exc.message[:200]}"
                ) from exc
            if len(self._blocked_navigations) > before:
                raise DomainNotAllowed(host_of(self._blocked_navigations[-1]))
            status = response.status if response is not None else None
            state = await self._state()
            self._baseline_conf = (
                detect_confirmation(state.url, state.text, portal=self._job.portal) is not None
            )
            self._trace("goto", target=url[:300], url=state.url, detail=f"HTTP {status}")
            await self._check_walls(state, status=status)
            self._note_form(state.url)

    async def observe(self, request: ObserveInput) -> ObserveOutput:
        """Accessibility snapshot with refs; ``submit_like`` marks gated controls."""
        async with self._lock:
            await self._guard()
            state = await self._state()
            await self._backstop(state)
            await self._check_walls(state)
            review = is_review_step(list(state.headings))
            for ref in self._refs.values():
                with contextlib.suppress(PlaywrightError):
                    await ref.handle.dispose()
            self._refs.clear()
            nodes: list[SnapshotNode] = []
            truncated = False
            for frame in self._page.frames:
                if frame != self._page.main_frame and not self._pin.allows_url(frame.url):
                    continue
                remaining = request.max_nodes - len(nodes)
                if remaining <= 0:
                    truncated = True
                    break
                frame_nodes, frame_truncated = await self._collect(
                    frame, remaining, review, len(nodes)
                )
                nodes.extend(frame_nodes)
                truncated = truncated or frame_truncated
            self._trace("observe", detail=f"{len(nodes)} nodes")
            return ObserveOutput(
                url=state.url, title=state.title[:300], nodes=nodes, truncated=truncated
            )

    async def _collect(
        self, frame: Frame, limit: int, review: bool, offset: int
    ) -> tuple[list[SnapshotNode], bool]:
        try:
            result = await frame.evaluate_handle(COLLECT_JS, limit)
        except PlaywrightError:
            return [], False
        try:
            info: object = await result.evaluate("r => r.info")
            truncated = bool(await result.evaluate("r => r.truncated"))
            elements = await result.get_property("elements")
            props = await elements.get_properties()
        finally:
            await result.dispose()
        raw_nodes = raw_nodes_from_js(info)
        nodes: list[SnapshotNode] = []
        for index, raw in enumerate(raw_nodes):
            handle = props.get(str(index))
            element = handle.as_element() if handle is not None else None
            if element is None:
                continue
            ref = f"e{offset + len(nodes) + 1}"
            self._refs[ref] = _Ref(element, frame)
            verdict = classify_control(
                raw.facts,
                review_step=review,
                allow_step_advance_submit=self._settings.allow_step_advance_submit,
            )
            nodes.append(
                SnapshotNode(
                    ref=ref,
                    role=raw.role[:50],
                    name=raw.name[:200],
                    value=raw.value,
                    required=raw.required,
                    disabled=raw.disabled,
                    checked=raw.checked,
                    options=list(raw.options[:60]),
                    depth=raw.depth,
                    submit_like=verdict.submit_like,
                )
            )
        return nodes, truncated

    async def extract(self, request: ExtractInput) -> ExtractOutput:
        """Structured fields from the page, deterministically (no model)."""
        async with self._lock:
            await self._guard()
            html = await self._page.content()
            self._trace("extract")
            return extract_fields(html, request.json_schema)

    async def act(self, request: ActInput) -> ActOutput:
        """One gated action, then the BF2 backstop (ADR-0005)."""
        async with self._lock:
            await self._guard()
            if self._status is not None:
                return self._refuse(
                    GateRefusalCode.ALREADY_SUBMITTED, f"application already {self._status.value}"
                )
            try:
                return await self._act(request)
            except _Refused as refused:
                return self._refuse(refused.code, refused.detail)

    async def _act(self, request: ActInput) -> ActOutput:
        resolved = await self._resolve(request.target)
        if resolved is None:
            raise _Refused(GateRefusalCode.UNKNOWN_TARGET, "no such element; observe again")
        handle, _frame = resolved
        facts = await self._facts(handle)
        if request.action in _TYPING:
            self._typing_pinned(facts)
        key = (request.action.value, request.target, request.value or "", str(request.artifact))
        if key == self._noop_key and self._noop_repeats >= self._settings.max_stuck_repeats:
            info = Parked(
                ParkReason.STUCK, f"{request.action.value} on {request.target} changed nothing"
            )
            if self._deps.events is not None:
                await self._deps.events.parked(self._job, info.info)
            raise info
        before = await self._state()
        if await self._backstop(before):
            return ActOutput(
                ok=False,
                refused=GateRefusalCode.ALREADY_SUBMITTED,
                detail="BF2 backstop: an earlier action submitted the form",
                url=before.url,
                page_changed=False,
                confirmation_detected=True,
                submitted_unplanned=True,
            )
        self._gate_check(request, facts, review_step=is_review_step(list(before.headings)))
        upload_path = self._upload_path(request) if request.action is ActAction.UPLOAD else None
        await self._charge_linkedin(self._page.url, request.action.value)
        nav_before = len(self._blocked_navigations)
        sub_before = len(self._blocked_submissions)
        error = await self._perform(request, handle, facts, upload_path)
        if self._settings.post_act_grace_ms:
            await asyncio.sleep(self._settings.post_act_grace_ms / 1000)
        await self._settle()
        switched = await self._adopt_popups()
        after = await self._state()
        hint = (
            f"<typed {len(request.value or '')} chars>"
            if request.action is ActAction.TYPE
            else (request.value or (request.artifact.value if request.artifact else ""))
        )
        unplanned = await self._backstop(after)
        if len(self._blocked_navigations) > nav_before and not unplanned:
            self._trace(
                request.action.value,
                target=request.target,
                facts=facts,
                value_hint=hint,
                outcome="blocked",
            )
            raise _Refused(
                GateRefusalCode.OFF_DOMAIN_NAVIGATION,
                f"navigation to {host_of(self._blocked_navigations[-1])} is not pinned",
            )
        if len(self._blocked_submissions) > sub_before and not unplanned:
            self._trace(
                request.action.value,
                target=request.target,
                facts=facts,
                value_hint=hint,
                outcome="blocked",
            )
            raise _Refused(
                GateRefusalCode.GATE_CLOSED, "this control tried to submit; use submit_application"
            )
        conf_after = detect_confirmation(after.url, after.text, portal=self._job.portal)
        changed = switched or after.fingerprint != before.fingerprint
        if changed:
            self._noop_key, self._noop_repeats = None, 0
        else:
            self._noop_repeats = self._noop_repeats + 1 if key == self._noop_key else 1
            self._noop_key = key
        self._trace(
            request.action.value,
            target=request.target,
            facts=facts,
            value_hint=hint,
            url=after.url,
            outcome="error" if error else "ok",
            detail=error or ("submitted_unplanned" if unplanned else ""),
        )
        if not unplanned:
            await self._check_walls(after)
        self._note_form(after.url)
        return ActOutput(
            ok=error is None,
            detail=error
            or ("BF2 backstop: the form was submitted by this action" if unplanned else ""),
            url=after.url,
            navigated=switched or after.url != before.url,
            page_changed=changed,
            confirmation_detected=conf_after is not None,
            submitted_unplanned=unplanned,
        )

    def _typing_pinned(self, facts: ElementFacts) -> None:
        for url in (self._page.url, facts.frame_url or self._page.url):
            try:
                self._pin.check_typing(url)
            except DomainNotAllowed as exc:
                raise _Refused(GateRefusalCode.OFF_DOMAIN_TYPING, exc.message) from exc

    def _gate_check(self, request: ActInput, facts: ElementFacts, *, review_step: bool) -> None:
        action = request.action
        if action in _CLICK_LIKE or (action is ActAction.UPLOAD and not facts.file_input):
            verdict = classify_control(
                facts,
                review_step=review_step,
                allow_step_advance_submit=self._settings.allow_step_advance_submit,
            )
            if verdict.submit_like:
                raise _Refused(
                    GateRefusalCode.SUBMIT_LIKE_CONTROL,
                    f"{facts.name[:80]!r} is a Submit control ({verdict.reason.value}); "
                    "only submit_application may press it",
                )
            href = facts.href or ""
            if href.lower().startswith(("http://", "https://")) and not self._pin.allows_url(href):
                raise _Refused(
                    GateRefusalCode.OFF_DOMAIN_NAVIGATION, f"link to {host_of(href)} is not pinned"
                )
        if action is ActAction.TYPE:
            value = request.value or ""
            if not facts.editable:
                raise _Refused(GateRefusalCode.UNKNOWN_TARGET, "not a text field")
            if facts.password:
                raise _Refused(
                    GateRefusalCode.UNKNOWN_TARGET, "password fields take fill_credential"
                )
            if ("\n" in value or "\r" in value) and not facts.multiline:
                raise _Refused(
                    GateRefusalCode.ENTER_IN_FIELD, "Enter is never sent in a form field"
                )
        if action is ActAction.SELECT and facts.tag != "select":
            raise _Refused(GateRefusalCode.UNKNOWN_TARGET, "not a native select; click the option")

    def _upload_path(self, request: ActInput) -> Path:
        artifact = (
            self._job.resume
            if request.artifact is UploadArtifact.RESUME
            else self._job.cover_letter
        )
        if artifact is None:
            raise _Refused(GateRefusalCode.UPLOAD_NOT_ALLOWED, "no cover letter for this job")
        path = Path(artifact.path)
        if not path.is_file():
            raise _Refused(GateRefusalCode.UPLOAD_NOT_ALLOWED, "the artifact file is missing")
        if _sha256_file(path) != artifact.sha256:
            raise _Refused(GateRefusalCode.UPLOAD_NOT_ALLOWED, "the artifact file changed (C10)")
        return path

    async def _perform(
        self,
        request: ActInput,
        handle: ElementHandle,
        facts: ElementFacts,
        upload_path: Path | None,
    ) -> str | None:
        limit = self._settings.action_timeout_ms
        try:
            match request.action:
                case ActAction.CLICK:
                    await self._click(handle, facts)
                case ActAction.TYPE:
                    await handle.fill(request.value or "", timeout=limit)
                case ActAction.SELECT:
                    await self._select(handle, request.value or "")
                case ActAction.CHECK | ActAction.UNCHECK:
                    await self._set_checked(handle, facts, request.action is ActAction.CHECK)
                case ActAction.UPLOAD:
                    if upload_path is None:
                        return "upload failed: no file"
                    if facts.file_input:
                        await handle.set_input_files(upload_path, timeout=limit)
                    else:
                        async with self._page.expect_file_chooser(timeout=limit) as chooser_info:
                            await handle.click(timeout=limit)
                        chooser = await chooser_info.value
                        await chooser.set_files(upload_path, timeout=limit)
                case ActAction.SCROLL:
                    await handle.scroll_into_view_if_needed(timeout=limit)
                    await self._page.mouse.wheel(0, 800)
        except PlaywrightError as exc:
            return f"{request.action.value} failed: {exc.message.splitlines()[0][:200]}"
        return None

    async def _click(self, handle: ElementHandle, facts: ElementFacts) -> None:
        if not facts.visible:
            await self._click_label(handle)
            return
        try:
            await handle.click(timeout=self._settings.action_timeout_ms)
        except PlaywrightError:
            if facts.tag == "input" and facts.type in {"radio", "checkbox"}:
                await self._click_label(handle)
            else:
                raise

    async def _click_label(self, handle: ElementHandle) -> None:
        label = (await handle.evaluate_handle("e => (e.labels && e.labels[0]) || e")).as_element()
        if label is None:
            msg = "element is not visible"
            raise PlaywrightError(msg)
        await label.click(timeout=self._settings.action_timeout_ms)

    async def _select(self, handle: ElementHandle, value: str) -> None:
        limit = self._settings.action_timeout_ms
        try:
            await handle.select_option(label=value, timeout=limit)
        except PlaywrightError:
            await handle.select_option(value=value, timeout=limit)

    async def _set_checked(self, handle: ElementHandle, facts: ElementFacts, checked: bool) -> None:
        limit = self._settings.action_timeout_ms
        if facts.visible and facts.tag == "input":
            try:
                await handle.set_checked(checked, timeout=limit)
                return
            except PlaywrightError:
                pass
        state: object = await handle.evaluate(
            "e => e.checked === undefined ? e.getAttribute('aria-checked') === 'true' : e.checked"
        )
        if bool(state) == checked:
            return
        if facts.visible:
            await handle.click(timeout=limit)
        else:
            await self._click_label(handle)

    async def _backstop(self, state: PageState) -> bool:
        """BF2 backstop: a confirmation that was not there when the page was opened, with
        no gated submit, means some action submitted the form. Record it once."""
        if self._status is not None or self._baseline_conf:
            return False
        conf = detect_confirmation(state.url, state.text, portal=self._job.portal)
        if conf is None:
            return False
        await self._record_unplanned(conf, state)
        return True

    async def _record_unplanned(self, conf: Confirmation, state: PageState) -> None:
        """BF2 backstop: mark ``submitted_unplanned`` and consume the key (ADR-0005)."""
        self._status = ApplyStatus.SUBMITTED_UNPLANNED
        _log.warning("BF2 backstop: unplanned submit detected on %s", host_of(state.url))
        await self._safe_evidence(EvidenceKind.CONFIRMATION, "unplanned-confirmation")
        await self._safe_evidence(EvidenceKind.SCREENSHOT, "unplanned-confirmation")
        consumed = await self._consume_key("BF2 backstop: unplanned submit")
        self._trace("backstop", url=state.url, detail=f"key consumed={consumed}; {conf.summary}")
        if self._deps.events is not None:
            await self._deps.events.submitted(self._job, unplanned=True, confirmation=conf.summary)

    def _submit_request(self, *, charges: bool, reason: str, autonomy: bool) -> SideEffectRequest:
        charge_list = (
            [
                BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY),
                BudgetCharge(
                    kind=BudgetKind.ACTIVE_APPLICATIONS_PER_COMPANY,
                    subject=normalize_company(self._job.posting.company) or None,
                ),
            ]
            if charges
            else []
        )
        return SideEffectRequest(
            kind=SideEffectKind.SUBMIT_APPLICATION,
            member_id=self.member_id,
            module=self._deps.module,
            opportunity_id=self.opportunity_id,
            idempotency_key=self._job.idempotency_key,
            charges=charge_list,
            autonomy=AutonomyAction.SUBMIT if autonomy else None,
            reason=reason,
        )

    async def _consume_key(self, reason: str) -> bool:
        """Consume the submit key for a submit that already happened (best effort).

        The policy contract has no "record a performed side effect" call, so this
        authorises a request and completes it as DONE; a cap refusal retries without
        charges. A kill switch or pause can still refuse: the store transition to
        ``submitted_unplanned`` then remains the record that the key is used (R1).
        """
        policy = self._deps.policy
        for charges in (True, False):
            try:
                auth = await policy.authorize(
                    self._submit_request(charges=charges, reason=reason, autonomy=False)
                )
            except IdempotencyConflict:
                return True
            except BudgetExceeded:
                continue
            except SnoozeHireError as exc:
                _log.warning("could not consume the submit key: %s", exc.code)
                return False
            await policy.complete(auth, SideEffectOutcome.DONE)
            return True
        return False

    async def _safe_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef | None:
        try:
            return await self._save_evidence(kind, label)
        except (PlaywrightError, OSError) as exc:
            _log.warning("evidence capture failed (%s): %s", kind.value, type(exc).__name__)
            return None

    # ------------------------------------------------------------------ evidence

    async def save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        """Capture evidence with secrets masked (BF3)."""
        async with self._lock:
            return await self._save_evidence(kind, label)

    async def _save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        store = self._deps.evidence
        secrets = tuple(self._secret_values)
        state = await self._state()
        if kind is EvidenceKind.SCREENSHOT:
            png = await self._page.screenshot(
                full_page=True, mask=self._mask_locators(), type="png"
            )
            ref = store.write_screenshot(png, label)
        elif kind is EvidenceKind.PAGE_HTML:
            ref = store.write_page(await self._page.content(), label, secrets)
        elif kind is EvidenceKind.STEP_TRACE:
            ref = store.write_trace(self.trace, label, secrets)
        else:
            conf = detect_confirmation(state.url, state.text, portal=self._job.portal)
            ref = store.write_confirmation(
                url=state.url, text=conf.text if conf else None, label=label, secrets=secrets
            )
        self._evidence_fp[kind] = state.fingerprint
        return ref

    # ------------------------------------------------------------------ submit

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        """Press Submit after every check (ADR-0005, R1, A6, A7, BF2, BF3, H4)."""
        async with self._lock:
            try:
                await self._guard()
            except SnoozeHireError as exc:
                return self._submit_refused(policy_refusal_code(exc), exc.message)
            if self._status is not None:
                return self._submit_refused(
                    GateRefusalCode.ALREADY_SUBMITTED.value, f"already {self._status.value}"
                )
            events = self._deps.events
            if events is not None and await events.already_submitted(self._job):
                return self._submit_refused(
                    GateRefusalCode.ALREADY_SUBMITTED.value, "the tracker shows it went out (A7)"
                )
            try:
                self._pin.check_typing(self._page.url)
            except DomainNotAllowed as exc:
                return self._submit_refused(
                    GateRefusalCode.OFF_DOMAIN_NAVIGATION.value, exc.message
                )
            resolved = await self._resolve(request.target)
            if resolved is None:
                return self._submit_refused(GateRefusalCode.UNKNOWN_TARGET.value, "no such element")
            handle, _frame = resolved
            if not await self._deps.ats_gate.ready(self._job):
                return self._submit_refused(
                    GateRefusalCode.ATS_LOOP_INCOMPLETE.value, "the tailor/score loop is not done"
                )
            state = await self._state()
            if await self._backstop(state):
                return self._submit_refused(
                    GateRefusalCode.ALREADY_SUBMITTED.value, "an earlier action submitted it (BF2)"
                )
            await self._check_walls(state)
            evidence = await self._pre_submit_evidence(state)
            if evidence is None:
                return self._submit_refused(
                    GateRefusalCode.EVIDENCE_MISSING.value, "save a screenshot and the page first"
                )
            try:
                await handle.click(trial=True, timeout=self._settings.action_timeout_ms)
            except PlaywrightError as exc:
                return self._submit_refused(
                    GateRefusalCode.UNKNOWN_TARGET.value, f"not clickable: {exc.message[:120]}"
                )
            invalid: object = await handle.evaluate(_INVALID_FIELDS_JS)
            if isinstance(invalid, list) and invalid:
                names = ", ".join(str(n) for n in cast("list[object]", invalid)[:5])
                return self._submit_refused(
                    GateRefusalCode.UNKNOWN_TARGET.value,
                    f"the form is not complete; fill these fields first: {names}",
                )
            if self._job.dry_run:
                self._trace("submit_application", target=request.target, outcome="dry_run")
                return SubmitApplicationOutput(
                    status=SubmitStatus.DRY_RUN,
                    detail="dry run: Submit was not pressed (H4)",
                    evidence=evidence,
                )
            try:
                await self._charge_linkedin(self._page.url, "submit")
                auth = await self._deps.policy.authorize(
                    self._submit_request(charges=True, reason="gated submit", autonomy=True)
                )
            except SnoozeHireError as exc:
                return self._submit_refused(policy_refusal_code(exc), exc.message, evidence)
            facts = await self._facts(handle)
            return await self._press_submit(handle, request.target, facts, auth, evidence)

    async def _pre_submit_evidence(self, state: PageState) -> list[EvidenceRef] | None:
        fresh = all(
            self._evidence_fp.get(k) == state.fingerprint
            for k in (EvidenceKind.SCREENSHOT, EvidenceKind.PAGE_HTML)
        )
        if not fresh:
            if not self._settings.auto_capture_pre_submit_evidence:
                return None
            for kind in (EvidenceKind.SCREENSHOT, EvidenceKind.PAGE_HTML):
                if await self._safe_evidence(kind, "pre-submit") is None:
                    return None
        await self._safe_evidence(EvidenceKind.STEP_TRACE, "pre-submit")
        return [r for r in self._deps.evidence.refs if r.label == "pre-submit"][-3:]

    async def _press_submit(
        self,
        handle: ElementHandle,
        target: str,
        facts: ElementFacts,
        auth: Authorization,
        evidence: list[EvidenceRef],
    ) -> SubmitApplicationOutput:
        policy = self._deps.policy
        events = self._deps.events
        self._gate_open = True
        conf: Confirmation | None = None
        detail = ""
        try:
            try:
                await handle.click(timeout=self._settings.action_timeout_ms)
            except PlaywrightError as exc:
                detail = f"click raised after authorisation: {exc.message[:120]}"
            conf, detail = await self._await_confirmation(detail)
        finally:
            self._gate_open = False
        if conf is not None:
            await policy.complete(auth, SideEffectOutcome.DONE)
            self._status = ApplyStatus.SUBMITTED
            self._trace("submit_application", target=target, facts=facts, detail=conf.summary)
            for kind in (EvidenceKind.CONFIRMATION, EvidenceKind.SCREENSHOT):
                ref = await self._safe_evidence(kind, "confirmation")
                if ref is not None:
                    evidence.append(ref)
            if events is not None:
                await events.submitted(self._job, unplanned=False, confirmation=conf.summary)
            return SubmitApplicationOutput(
                status=SubmitStatus.SUBMITTED,
                detail=conf.text or "confirmation URL detected",
                confirmation_url=conf.url or self._page.url,
                evidence=evidence,
            )
        await policy.complete(auth, SideEffectOutcome.UNCERTAIN)
        self._status = ApplyStatus.UNKNOWN
        self._trace(
            "submit_application", target=target, facts=facts, outcome="unknown", detail=detail
        )
        ref = await self._safe_evidence(EvidenceKind.SCREENSHOT, "submit-unknown")
        if ref is not None:
            evidence.append(ref)
        if events is not None:
            await events.unknown(self._job, detail=detail or "no confirmation appeared")
        return SubmitApplicationOutput(
            status=SubmitStatus.UNKNOWN,
            detail=detail or "no confirmation appeared; re-check before any retry (BF2)",
            evidence=evidence,
        )

    async def _await_confirmation(self, detail: str) -> tuple[Confirmation | None, str]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.confirmation_wait_ms / 1000
        nav_before = len(self._blocked_navigations)
        while True:
            await self._settle()
            await self._adopt_popups()
            try:
                state = await self._state()
            except PlaywrightError:
                state = None
            if state is not None:
                conf = detect_confirmation(state.url, state.text, portal=self._job.portal)
                if conf is not None:
                    return conf, detail
            if len(self._blocked_navigations) > nav_before:
                host = host_of(self._blocked_navigations[-1])
                return None, f"redirected off the pinned domains to {host}"
            if loop.time() >= deadline:
                return None, detail
            await asyncio.sleep(0.25)

    def _submit_refused(
        self, code: str, detail: str, evidence: list[EvidenceRef] | None = None
    ) -> SubmitApplicationOutput:
        self._trace("submit_application", outcome="refused", detail=f"{code}: {detail}")
        return SubmitApplicationOutput(
            status=SubmitStatus.REFUSED, refusal=code, detail=detail[:500], evidence=evidence or []
        )

    # ------------------------------------------------------------------ secrets

    async def fill_credential(self, request: FillCredentialInput) -> ToolOk:
        """Type a portal credential from the vault; the value is never returned (SEC1, B5)."""
        async with self._lock:
            await self._guard()
            if self._status is not None:
                return ToolOk(ok=False, detail="application already submitted")
            resolved = await self._resolve(request.target)
            if resolved is None:
                return ToolOk(ok=False, detail="no such element")
            handle, _frame = resolved
            facts = await self._facts(handle)
            try:
                self._typing_pinned(facts)
            except _Refused as refused:
                return ToolOk(ok=False, detail=refused.code.value)
            if not facts.editable:
                return ToolOk(ok=False, detail="not a text field")
            if (request.field is CredentialField.PASSWORD) != facts.password:
                return ToolOk(ok=False, detail="field type does not match the credential")
            host = host_of(facts.frame_url or self._page.url)
            accounts = self._deps.accounts
            account = await accounts.account_for(self.member_id, host) if accounts else None
            if account is None or not host_matches(host, account.host):
                return ToolOk(ok=False, detail="no portal account for this host; sign in by hand")
            try:
                auth = await self._deps.policy.authorize(
                    SideEffectRequest(
                        kind=SideEffectKind.FILL_CREDENTIAL,
                        member_id=self.member_id,
                        module=self._deps.module,
                        opportunity_id=self.opportunity_id,
                        autonomy=AutonomyAction.PORTAL_SIGN_IN,
                        reason=f"type {request.field.value} on {host}",
                    )
                )
            except SnoozeHireError as exc:
                return ToolOk(ok=False, detail=policy_refusal_code(exc))
            value = await self._credential_value(request.field, account)
            if value is None:
                await self._deps.policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
                return ToolOk(ok=False, detail=f"no {request.field.value} stored")
            if request.field is CredentialField.PASSWORD:
                self._secret_values.add(value)
                if facts.stable_selector:
                    self._mask_selectors.add(facts.stable_selector)
            try:
                await handle.fill(value, timeout=self._settings.action_timeout_ms)
            except PlaywrightError:
                await self._deps.policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
                return ToolOk(ok=False, detail="could not type into the field")
            await self._deps.policy.complete(auth, SideEffectOutcome.DONE)
            self._trace(
                "fill_credential", target=request.target, facts=facts, value_hint="[secret]"
            )
            return ToolOk(ok=True, detail=f"{request.field.value} typed")

    async def _credential_value(
        self, field_kind: CredentialField, account: PortalAccount
    ) -> str | None:
        if field_kind is CredentialField.USERNAME:
            return account.username
        if field_kind is CredentialField.EMAIL:
            return str(account.email) if account.email else None
        secrets: SecretStore | None = self._deps.secrets
        if secrets is None:
            return None
        try:
            secret = await secrets.get(account.password_ref)
        except SecretUnavailable:
            return None
        return secret.get_secret_value()

    def _otp_senders(self) -> list[str]:
        if self._deps.otp_sender_domains:
            return list(self._deps.otp_sender_domains)
        domains = sorted(
            {p for p in self._pin.pins if "." in p and not p.replace(".", "").isdigit()}
        )
        return domains or ["localhost"]

    async def fill_otp(self, request: FillOtpInput) -> FillOtpOutput:
        """Fetch the emailed code or link and enter it; never returned (B4, BF4, SEC1)."""
        async with self._lock:
            await self._guard()
            form = self._form_key(self._page.url)
            used = self._otp_reads.get(form, 0)
            mail = self._deps.mail
            if mail is None:
                return FillOtpOutput(
                    status=FillOtpStatus.REFUSED, reads_used=used, detail="no mailbox"
                )
            if used >= 2:
                return FillOtpOutput(
                    status=FillOtpStatus.REFUSED,
                    reads_used=used,
                    detail="OTP read limit reached (BF4)",
                )
            handle: ElementHandle | None = None
            facts: ElementFacts | None = None
            if request.kind is OtpKind.CODE:
                resolved = await self._resolve(request.target or "")
                if resolved is None:
                    return FillOtpOutput(
                        status=FillOtpStatus.REFUSED, reads_used=used, detail="no such element"
                    )
                handle = resolved[0]
                facts = await self._facts(handle)
                try:
                    self._typing_pinned(facts)
                except _Refused as refused:
                    return FillOtpOutput(
                        status=FillOtpStatus.REFUSED, reads_used=used, detail=refused.code.value
                    )
                if not facts.editable:
                    return FillOtpOutput(
                        status=FillOtpStatus.REFUSED, reads_used=used, detail="not a text field"
                    )
            try:
                auth = await self._deps.policy.authorize(
                    SideEffectRequest(
                        kind=SideEffectKind.FETCH_OTP,
                        member_id=self.member_id,
                        module=self._deps.module,
                        opportunity_id=self.opportunity_id,
                        autonomy=AutonomyAction.OTP,
                        charges=[
                            BudgetCharge(kind=BudgetKind.OTP_READS_PER_FORM, subject=form[:200])
                        ],
                        reason=f"read the {request.kind.value} OTP for {host_of(self._page.url)}",
                    )
                )
            except SnoozeHireError as exc:
                return FillOtpOutput(
                    status=FillOtpStatus.REFUSED, reads_used=used, detail=policy_refusal_code(exc)
                )
            now = self._deps.clock()
            seen = self._form_seen_at.get(form, now)
            otp_request = OtpRequest(
                member_id=self.member_id,
                opportunity_id=self.opportunity_id,
                sender_domains=self._otp_senders(),
                requested_at=min(seen, now) - timedelta(seconds=30),
                window_seconds=self._settings.otp_window_seconds,
                max_reads=2 - used,
                kind=request.kind,
                form_id=form[:200],
            )
            try:
                result = await mail.fetch_otp(otp_request)
            except SnoozeHireError as exc:
                await self._deps.policy.complete(auth, SideEffectOutcome.UNCERTAIN)
                return FillOtpOutput(
                    status=FillOtpStatus.NOT_FOUND, reads_used=used, detail=exc.code
                )
            await self._deps.policy.complete(auth, SideEffectOutcome.DONE)
            total = min(2, used + max(result.reads_used, 1))
            self._otp_reads[form] = total
            if not result.found:
                self._trace("fill_otp", target=request.target or "", outcome="not_found")
                return FillOtpOutput(
                    status=FillOtpStatus.NOT_FOUND, reads_used=total, detail="no code yet"
                )
            return await self._enter_otp(request, handle, facts, result.code, result.link, total)

    async def _enter_otp(
        self,
        request: FillOtpInput,
        handle: ElementHandle | None,
        facts: ElementFacts | None,
        code: SecretStr | None,
        link: SecretStr | None,
        total: int,
    ) -> FillOtpOutput:
        if request.kind is OtpKind.CODE:
            value = code.get_secret_value() if code is not None else None
            if handle is None or not value:
                return FillOtpOutput(
                    status=FillOtpStatus.NOT_FOUND, reads_used=total, detail="no code in the mail"
                )
            self._secret_values.add(value)
            if facts is not None and facts.stable_selector:
                self._mask_selectors.add(facts.stable_selector)
            await handle.fill(value, timeout=self._settings.action_timeout_ms)
            self._trace("fill_otp", target=request.target or "", facts=facts, value_hint="[secret]")
            return FillOtpOutput(
                status=FillOtpStatus.FILLED, reads_used=total, detail="code entered"
            )
        url = link.get_secret_value() if link is not None else None
        if not url:
            return FillOtpOutput(
                status=FillOtpStatus.NOT_FOUND, reads_used=total, detail="no link in the mail"
            )
        self._secret_values.add(url)
        if not self._pin.allows_url(url):
            self._trace("fill_otp", outcome="refused", detail="verification link is off-domain")
            return FillOtpOutput(
                status=FillOtpStatus.REFUSED, reads_used=total, detail="link is not pinned"
            )
        await self._page.goto(url, wait_until="domcontentloaded")
        self._trace("fill_otp", value_hint="[secret link]", url=host_of(url))
        return FillOtpOutput(
            status=FillOtpStatus.LINK_OPENED, reads_used=total, detail="link opened"
        )
