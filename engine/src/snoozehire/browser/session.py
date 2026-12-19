"""The gated browser session: the only way the engine, adapters and model runs touch a
page (ADR-0005, R1, S3, SEC1, BF2-BF5, S1, S7).

:class:`GatedSession` implements :class:`~snoozehire.contracts.adapters.ApplySession`:

* **Domain pinning.** Top-level navigations (``goto``, clicks, redirects, popups) are
  routed through the pin; off-domain ones are aborted. Typing is refused on pages and
  frames outside the pin, and on another company's tenant of a multi-tenant ATS
  (:func:`~.hosts.tenant_of`). With ``live`` off, no non-loopback host is reachable.
* **Submit gate.** ``act`` refuses submit-like controls (see :mod:`.classify`), refuses
  clicks on containers, checks the element under the actual click point and every
  control inside the target, and never sends Enter in a single-line field; there is no
  key-press or script action. While the gate is closed, known ATS submission endpoints
  are aborted (:mod:`.interception`); in a dry run, every write request outside an act
  and every form post that is not a plain step button is aborted too (H4).
  ``submit_application`` is the only way to press Submit, after the kill switch, tracker
  re-check (A7), pinning and tenant, ATS-loop, evidence (BF3), idempotency and cap checks.
* **BF2 backstop** after every ``act``: a confirmation that was not seen before in this
  session (in the main frame or any pinned frame) marks the opportunity
  ``submitted_unplanned`` and consumes its idempotency key. Confirmation-like text that
  was already on the landing page stays known and never switches the backstop off.
* **Walls.** CAPTCHA and bot walls raise :class:`~snoozehire.contracts.errors.Blocked`
  (park, BF5); an expired sign-in parks with "sign in again"; a LinkedIn warning pauses
  every module (S7).
* **LinkedIn budget.** Every LinkedIn navigation and action is charged and paced (S1).
* **Secrets.** ``fill_credential`` and ``fill_otp`` type secrets inside the engine; they
  never appear in outputs, logs, traces or evidence (SEC1, B4). Every model-facing string
  is scrubbed of the typed secrets, OTP and password fields show ``[secret]``, and a
  verification link's tokens are masked in URLs.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, quote, quote_plus, urlsplit

from playwright.async_api import (
    BrowserContext,
    CDPSession,
    Download,
    ElementHandle,
    FileChooser,
    Frame,
    Locator,
    Page,
    Position,
    Request,
    Response,
    Route,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import SecretStr

from snoozehire.contracts.adapters import ApplyJob, ApplyStatus
from snoozehire.contracts.connectors import (
    MailConnector,
    Notification,
    NotificationKind,
    OtpRequest,
    PortalAccount,
    Priority,
    SecretRef,
    SecretStore,
)
from snoozehire.contracts.errors import (
    AdapterError,
    AutonomyDisabled,
    Blocked,
    BudgetExceeded,
    DomainNotAllowed,
    FailureKind,
    GateRefusalCode,
    GateRefused,
    HeadlessRefused,
    IdempotencyConflict,
    KillSwitchEngaged,
    ModulePaused,
    Parked,
    PolicyRefused,
    SecretUnavailable,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import ParkReason, PortalKind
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
    ObserveScreenshotInput,
    ObserveScreenshotOutput,
    OtpChannel,
    OtpKind,
    SnapshotNode,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
    ToolOk,
    UploadArtifact,
)
from snoozehire.live import LivePublisher
from snoozehire.mail.otp import otp_sender_domains, otp_sender_name
from snoozehire.phone.codes import site_words
from snoozehire.phone.source import TextCodeRequest, TextCodes
from snoozehire.vault.names import portal_authenticator
from snoozehire.vault.totp import AuthenticatorKey, seconds_left, totp
from snoozehire.vault.totp import loads as load_authenticator

from .classify import (
    ElementFacts,
    GateVerdict,
    classify_control,
    is_review_step,
    is_step_control,
)
from .confirm import Confirmation, ConfirmationTracker, detect_confirmation
from .dates import MONTH_NAMES, DateFormat, date_readings, field_format
from .evidence import EvidenceStore, TraceEntry
from .extract import extract_fields
from .hosts import (
    KNOWN_ATS_HOSTS,
    HostPin,
    employer_domain,
    host_matches,
    host_of,
    on_job_platform,
    path_pins_for_job,
    pins_for_job,
    same_owner,
    tenant_of,
)
from .interception import is_submission_request
from .linkedin import LinkedInMeter, is_linkedin_host
from .naukri import NaukriBudgetExhausted, NaukriMeter, is_naukri_host
from .screenshot import POINT_JS, shrink
from .services import (
    HELD_PREFIX,
    AccountLookup,
    ApplyEvents,
    AtsGate,
    ConfirmsAccounts,
    FindsAccounts,
    KnowsSignUpEmail,
)
from .settings import BrowserMode, BrowserSettings
from .snapshot import (
    BOX_TARGETS_JS,
    CLICK_POINT_JS,
    COLLECT_JS,
    FACTS_JS,
    PAGE_JS,
    PageState,
    click_point_from_js,
    facts_from_js,
    page_state_from_js,
    raw_nodes_from_js,
)
from .values import KnownValues
from .walls import WallKind, WallSignal, detect_wall, raise_for_wall
from .window import show_window

__all__ = ["GatedSession", "SessionDeps", "fit_to_length", "policy_refusal_code"]

_log = logging.getLogger(__name__)

_CONTENT_TRIES = 4
"""Reads of the page HTML while it is mid-navigation before the error is raised."""

_SCREENSHOT_TIMEOUT_MS = 15_000
"""Per screenshot attempt (the full page, then the visible part), well under a step."""

_SHOT_MASK_ATTR = "data-snoozehire-mask"
"""Marks the frame element of another site's frame so ``observe_screenshot`` blanks it."""
_SHOT_SCHEMES = frozenset({"http", "https"})
_POINT_NOT_CONTROL = frozenset({"iframe", "frame", "html", "body"})

_REF = re.compile(r"^e\d+$")
_FORM_PROBE_JS = r"""
() => {
  const visible = (e) => {
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const labelOf = (e) => {
    let t = e.labels && e.labels[0] ? e.labels[0].innerText : '';
    const by = e.getAttribute('aria-labelledby');
    if (!t && by) {
      t = by.split(/\s+/).map((i) => (document.getElementById(i) || {}).innerText || '').join(' ');
    }
    if (!t) t = e.getAttribute('aria-label') || e.getAttribute('placeholder') || '';
    if (!t) t = e.getAttribute('name') || e.id || '';
    return clean(t).slice(0, 80);
  };
  const controls = [...document.querySelectorAll(
    'input:not([type=hidden]), select, textarea, [role=combobox], [role=radiogroup]'
  )].filter(visible);
  const fields = controls.map((e) => e.id || e.getAttribute('name') || labelOf(e));
  const blockers = [];
  for (const e of controls) {
    const missing = e.validity ? !e.validity.valid : false;
    if (!missing && e.getAttribute('aria-invalid') !== 'true') continue;
    const message = clean(e.validationMessage) || 'missing or invalid';
    blockers.push(labelOf(e) + ': ' + message);
  }
  const notes = document.querySelectorAll(
    '[role=alert], [aria-live=assertive], [class*="error" i], [class*="invalid" i]'
  );
  for (const n of notes) {
    if (n.children.length || !visible(n)) continue;
    const t = clean(n.innerText);
    if (t && t.length < 200) blockers.push(t);
  }
  return {fields, blockers: [...new Set(blockers)].slice(0, 12)};
}
"""
"""What blocks a form step, read without side effects (no ``checkValidity`` event):
the step's visible fields (to tell "same step" from "next step") and the fields the
page marks missing or invalid plus its error notes."""


_UPLOAD_TRIGGERS_JS = r"""
(input) => {
  const shown = (e) => {
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0) {
      return false;
    }
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const WORDS = /upload|browse|choose (a )?file|select (a )?file|attach|from (my )?(device|computer)|\bresume\b|\bcv\b/i;
  const out = [];
  const add = (e) => { if (e && e !== input && !out.includes(e) && shown(e)) out.push(e); };
  for (const l of (input.labels || [])) add(l);
  let p = input.parentElement;
  for (let depth = 0; p && depth < 8 && out.length < 3; depth += 1, p = p.parentElement) {
    if (p === document.body || p === document.documentElement) break;
    // A container holding another file input: its buttons may be that input's.
    if ([...p.querySelectorAll('input[type=file]')].some((f) => f !== input)) break;
    for (const e of p.querySelectorAll('button,[role=button],a,label')) {
      const href = e.tagName === 'A' ? (e.getAttribute('href') || '').trim() : '';
      if (href && !href.startsWith('#') && !/^javascript:/i.test(href)) continue;  // a real link
      const t = (e.innerText || e.getAttribute('aria-label') || e.getAttribute('title') || '')
        .replace(/\s+/g, ' ').trim();
      if (t && t.length <= 60 && WORDS.test(t)) add(e);
    }
  }
  return out.slice(0, 3);
}
"""
"""The visible controls that stand for a hidden file input (its label, or a nearby
"Upload" / "From Device" button), nearest first. Seen live on Avature: the hidden input's
own trigger also sets the page's upload mode and shows the step's Continue; files set on
the input alone left the step hidden (one site) or posted "upload later" (another)."""
_TRIGGER_CHOOSER_MS = 3_000
"""How long a trigger click may take to open the file picker."""
_BOX_POLLS = 10
_BOX_POLL_S = 0.1
"""How long a clicked box may take to show its new state before the next way to click it
is tried (a second's worth of looks)."""
_RENDER_POLL_S = 0.5
"""How often observe looks again at a page that shows nothing yet."""


_DROPDOWN_ROLES = frozenset({"combobox", "listbox"})
_SHOWN_VALUE_JS = """(e) => {
  const own = (e.value || e.innerText || e.getAttribute('aria-label') || '').trim();
  const box = e.closest('[role=combobox]') || e.parentElement || e;
  return own + ' ' + (box.innerText || '').trim();
}"""
"""What a custom dropdown shows after a choice: its own value or text, and its box's."""

_DATE_FIELD_JS = r"""(e) => {
  const str = (v) => (typeof v === 'string' ? v : '');
  const labels = e.labels ? [...e.labels].map((l) => l.innerText).join(' ') : '';
  const by = (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
    .map((i) => (document.getElementById(i) || {}).innerText || '').join(' ');
  const words = [e.id, e.getAttribute('name'), e.getAttribute('placeholder'),
    e.getAttribute('aria-label'), labels, by].map(str).join(' ');
  let picker = /date|calendar|picker/i.test(str(e.className));
  for (let p = e.parentElement, n = 0; p && !picker && n < 4; p = p.parentElement, n += 1) {
    picker = /date|calendar|picker/i.test(str(p.className));
  }
  return {
    native: e.tagName === 'INPUT' && e.type === 'date',
    readonly: !!e.readOnly,
    placeholder: str(e.getAttribute('placeholder')).slice(0, 40),
    label: [labels, by, str(e.getAttribute('aria-label'))].join(' ').slice(0, 200),
    dateish: picker || /date|\bdob\b|birth|\bdd\b|yyyy/i.test(words),
  };
}"""
"""Whether a field is a date field: a native date input, or a text field whose name,
label, placeholder or wrapper says date (a picker's own classes included)."""

_CALENDAR_JS = r"""(input) => {
  const shown = (e) => {
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const own = (e) => (e.innerText || e.textContent || '').trim();
  const isCell = (e) => /^\d{1,2}$/.test(own(e)) && ![...e.children].some((k) => own(k) === own(e));
  const cells = (root) => [...root.querySelectorAll('*')].filter((c) => isCell(c) && shown(c));
  const isGrid = (root) => cells(root).length >= 28;
  const reach = (e) => {
    let n = 0;
    for (let p = e; p; p = p.parentElement, n += 1) if (p.contains(input)) return n;
    return 1e6;
  };
  const MONTH = /^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)/i;
  const texts = (s) => [...s.options].map((o) => o.text.trim())
    .filter((t) => t && !/^(select|choose|-)/i.test(t));
  // A calendar holds day numbers and its own selects, never other form fields.
  const fields = (p) => [...p.querySelectorAll('input:not([type=hidden]),textarea')]
    .filter((f) => f !== input).length + p.querySelectorAll('select').length;
  const rootOf = (e) => {
    for (let p = e, n = 0; p && n < 8; p = p.parentElement, n += 1) {
      if (fields(p) > 3) return null;
      if (isGrid(p)) return p;
    }
    return null;
  };
  // A picker's own month and year selects sit in a calendar (a grid of day numbers);
  // a form's "graduation month" select does not.
  const selects = [...document.querySelectorAll('select')]
    .filter((s) => s !== input && shown(s) && rootOf(s));
  const nearest = (list) => list.sort((a, b) => reach(a) - reach(b))[0] || null;
  const monthSelect = nearest(selects.filter((s) => {
    const t = texts(s);
    return t.length === 12 && t.every((x) => MONTH.test(x));
  }));
  const yearSelect = nearest(selects.filter((s) => {
    const t = texts(s);
    return t.length >= 2 && t.every((x) => /^\d{4}$/.test(x));
  }));
  let root = rootOf(monthSelect || yearSelect || input);
  if (!root) {
    const boxes = [...document.querySelectorAll(
      '[role=grid],[role=dialog],[class*="calendar" i],[class*="picker" i],table'
    )].filter((b) => shown(b) && isGrid(b));
    root = nearest(boxes.filter((b) => !boxes.some((o) => o !== b && b.contains(o))));
  }
  return {monthSelect, yearSelect, root};
}"""
"""The open calendar of a date field: its month and year selects (when it has them) and
the element holding its day grid, nearest the field."""

_DAY_CELL_JS = r"""(root, {year, day, name, monthShown}) => {
  const shown = (e) => {
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const own = (e) => (e.innerText || e.textContent || '').trim();
  const near = (c, read) => {
    for (let p = c, n = 0; p && p !== root && n < 3; p = p.parentElement, n += 1) {
      const v = read(p);
      if (v) return v;
    }
    return '';
  };
  const off = (c) => near(c, (p) => {
    const cls = typeof p.className === 'string' ? p.className : '';
    return /outside|other-?month|(prev|next)-?month|(prev|next)monthday|adjacent|not-?current|disabled/i
      .test(cls) || p.getAttribute('aria-disabled') === 'true' || p.hasAttribute('disabled');
  });
  const label = (c) => near(c, (p) => (p.getAttribute('aria-label') || p.getAttribute('title') || '')
    .toLowerCase());
  const days = [...root.querySelectorAll('*')].filter((c) => shown(c) && own(c) === String(day)
    && ![...c.children].some((k) => own(k) === own(c)));
  const dayWord = new RegExp('(^|\\D)0?' + day + '(st|nd|rd|th)?(\\D|$)');
  const named = days.filter((c) => {
    const a = label(c);
    return a.includes(String(year)) && a.includes(name.slice(0, 3))
      && dayWord.test(a.replace(String(year), ' '));
  });
  if (named.length === 1) return off(named[0]) ? null : named[0];
  if (!monthShown) return null;
  const plain = days.filter((c) => !off(c));
  return plain.length === 1 ? plain[0] : null;
}"""
"""The one day cell of a calendar for the date: by its accessible name (month, day and
year), else, once the calendar shows the month, the one in-month cell with that number.
Never a day outside the month or one the picker disables."""


def _is_dropdown(facts: ElementFacts) -> bool:
    """A custom dropdown ``select`` may drive: only an element that says it is one (an
    ARIA combobox or listbox, or ``aria-haspopup=listbox``), never a plain button, so a
    ``select`` can never press Next or Continue."""
    return facts.role in _DROPDOWN_ROLES or facts.haspopup in {"listbox", "true"}


def _option_key(text: str) -> str:
    return " ".join(re.sub(r"[^\w+]+", " ", text.casefold()).split())


def _strings(value: object) -> list[str]:
    """``value`` as a list of strings (a JS array from ``evaluate``), else empty."""
    if not isinstance(value, list):
        return []
    return [str(item) for item in cast("list[object]", value)]


_HANDOFF_WALLS = frozenset({WallKind.SIGN_IN})
"""Walls the member can clear in a visible window (never an account warning, S7). Never
a CAPTCHA or bot check (requirements §12, 20 December 2026): the member is not called
in for one; the job parks at once and the engine retries it later or skips it."""
_NAUKRI_PAUSES = frozenset({WallKind.CAPTCHA, WallKind.BOT_WALL, WallKind.ACCOUNT_WARNING})
"""Walls on Naukri that pause applying there until the member releases it (S7)."""
_HANDOFF_POLL_S = 3.0
_REFUSES_HEADLESS = re.compile(r"net::ERR_HTTP2_PROTOCOL_ERROR")
"""How a site that drops headless browsers shows up (seen live on a careers site, 1 December
2026: a plain client gets the page, the background browser this error)."""
_SELECTOR_PREFIXES = ("css=", "role=", "text=")
_NEW_TAB_JS = """e => {
  const a = e.closest('a[href],area[href]');
  const t = ((a && a.target) || '').toLowerCase();
  return !!t && !['_self', '_parent', '_top'].includes(t);
}"""
"""True when a click on the element follows a link into a new tab (``target=_blank``)."""
_MAINTENANCE_PAGES = (("community.workday.com", "/maintenance"),)
"""(host, path prefix) of a hiring platform's own maintenance page. Seen live: a Workday
tenant in its maintenance window sent the browser to Workday's community site, and the
job asked the member to allow all of workday.com instead of saying the site was down."""


def _maintenance_page(url: str) -> bool:
    path = urlsplit(url).path
    return any(host_of(url) == h and path.startswith(p) for h, p in _MAINTENANCE_PAGES)


_PLAIN_NUMBER = re.compile(r"\d+(?:\.(\d+))?")


def fit_to_length(value: str, max_length: int | None) -> str:
    """``value`` as it fits a field that takes ``max_length`` characters. A decimal is
    rounded to fewer places ("12.75" in 3 characters is "13", in 4 "12.8"), never cut
    ("12."), and a number that cannot fit stays whole, so a field never gets another
    amount; other text is cut to fit. Seen live: a CTC of 12.75 typed into a 3-character
    "LPA" field read "12." and the page then showed 0."""
    if not max_length or max_length <= 0 or len(value) <= max_length:
        return value
    number = _PLAIN_NUMBER.fullmatch(value.strip())
    if number is None:
        return value[:max_length]
    for places in range(len(number.group(1) or ""), -1, -1):
        rounded = str(Decimal(number.group(0)).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP))
        if len(rounded) <= max_length:
            return rounded
    return value


_CLICK_LIKE = frozenset({ActAction.CLICK, ActAction.CHECK, ActAction.UNCHECK})
"""Actions that can end in a click, so the submit gate classifies their target."""
_TYPING = frozenset({ActAction.TYPE, ActAction.SELECT, ActAction.UPLOAD})
_OTP_MASK = "input[autocomplete='one-time-code']"
_MASK = "[secret]"
_HOLD_WAIT_MS = 6000

_SITE_REFUSALS: dict[str, dict[int, str]] = {
    "naukri.com": {
        403: "the site refused it (its daily application limit, or the account)",
        406: "the site asked for a CAPTCHA",
        429: "the site is rate-limiting",
    },
}
"""Per site, the statuses its own apply request answers when it refused the application
(seen in open-source Naukri tools: 403 with "Daily quota of jobs exceeded", 406 when it
wants a reCAPTCHA). The page then shows only a generic error, so the request's status is
the only sign nothing went out."""
"""How long begin_submit looks for a confirmation before holding the outcome: a site
with no questions confirms at once; one that asks them opens its questions instead."""
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_FIELDS_WINDOW = "fields"
"""Dry-run write window of a field action (type, select, check, upload): XHR (autosave,
upload) only, no form post. A click on a control gets no write window at all (H4)."""
_CHOICE_ROLES = frozenset({"radio", "checkbox", "switch", "option", "menuitemradio"})
"""Roles whose click or check chooses an answer (QA1: the choice must be traced)."""
_INVALID_FIELDS_JS = """(e) => {
  const c = e.closest('button,input') || e;
  const f = c.form || e.closest('form');
  if (!f || c.formNoValidate || f.noValidate) return [];
  const nameOf = (x) => {
    if (x.labels && x.labels[0]) return x.labels[0].innerText;
    if (x.getAttribute('aria-label')) return x.getAttribute('aria-label');
    if (!x.name && !x.id) {
      for (let p = x.parentElement, i = 0; p && i < 4; p = p.parentElement, i += 1) {
        const l = p.querySelector('label');
        if (l && l.innerText.trim()) return l.innerText;
      }
    }
    return x.name || x.id || x.type;
  };
  return [...f.elements].filter((x) => x.willValidate && !x.checkValidity())
    .map((x) => nameOf(x).replace(/\\s+/g, ' ').trim().slice(0, 60));
}"""
"""Names of the fields that would make the browser block the submit (HTML5 validation).
A field with no name of its own is named by the label of the question it sits in: seen
live (Greenhouse): four type-aheads typed into but never picked from left react-select's
unnamed required stand-ins empty, and the job parked as "fill these fields first: text,
text, text, text"."""

_FIELD_ERRORS_JS = r"""() => {
  const pattern = /\b(this field is required|is required|required field|please (enter|select|fill|choose|provide)|invalid input|not valid|must be (a|an|at)\b)/i;
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.children.length || !el.offsetParent) continue;
    const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
    if (text && text.length <= 120 && pattern.test(text)) out.push(text);
    if (out.length >= 30) break;
  }
  return out;
}"""
"""Visible field-error messages a site's own validation shows (custom widgets included)."""


_OTP_PROMPT = re.compile(
    r"verification (?:code|link|e-?mail)|one[- ]time (?:pass ?code|password|code)|\botp\b|"
    r"pass ?code|security code|confirmation code|"
    r"(?:code|link) (?:we|was|has been) (?:just )?(?:sent|e-?mailed)|"
    r"(?:sent|e-?mailed) (?:you )?(?:an? |the )?(?:\d[- ]?digit )?(?:code|link)|"
    r"enter (?:the|your) (?:\d[- ]?digit )?code|verify your (?:e-?mail|phone|account)",
    re.IGNORECASE,
)
"""Page text that asks for an emailed code or link (B4): ``fill_otp`` needs one."""
_CODE_WORD = re.compile(r"\bcode\b|\botp\b|\bpin\b|pass ?code|verification", re.IGNORECASE)
_SMS_PROMPT = re.compile(
    r"\bsms\b|\btext(?:ed)?\b|\bphone\b|\bmobile\b|(?:sent|texted) to [^.]{0,30}\d{2}|"
    r"ending (?:in|with) \d{2}",
    re.IGNORECASE,
)
"""Page text that asks for a code sent to the member's phone."""
_AUTHENTICATOR_PROMPT = re.compile(
    r"authenticator|authentication app|verification app|security app|"
    r"two[- ](?:factor|step)|2-?step|\b2fa\b|\bmfa\b|multi[- ]factor|\btotp\b",
    re.IGNORECASE,
)
"""Page text that asks for a code from an authenticator app."""
_EMAIL_WORD = re.compile(r"e-?mail|inbox", re.IGNORECASE)
_TOTP_FRESH_SECONDS = 3.0
"""An authenticator code with less time left than this is typed from the next period."""


def _other_channel(text: str) -> str | None:
    if _AUTHENTICATOR_PROMPT.search(text):
        return "the page asks for an authenticator-app code: use channel authenticator"
    if _SMS_PROMPT.search(text):
        return "the page asks for a code sent to the phone: use channel sms"
    if _EMAIL_WORD.search(text):
        return "the page asks for an emailed code: use channel email"
    return None


def _channel_refusal(channel: OtpChannel, text: str) -> str | None:
    """Why the page's text does not ask for a ``channel`` code, else None (B4)."""
    if channel is OtpChannel.EMAIL:
        if _OTP_PROMPT.search(text):
            return None
        return "the page does not ask for an emailed code or link"
    if not (_OTP_PROMPT.search(text) or _CODE_WORD.search(text)):
        return "the page does not ask for a code"
    if channel is OtpChannel.SMS and not _SMS_PROMPT.search(text):
        return _other_channel(text) or "the page does not ask for a code sent to the phone"
    if channel is OtpChannel.AUTHENTICATOR and not _AUTHENTICATOR_PROMPT.search(text):
        return _other_channel(text) or "the page does not ask for an authenticator-app code"
    return None


_OTP_LABEL = re.compile(
    r"verification|one[- ]time|\botp\b|pass ?code|security code|confirmation code|"
    r"(?:login|log-in|sign[- ]?in|access|authentication|e-?mail|sms|\d[- ]?digit) code",
    re.IGNORECASE,
)
"""A one-time-code label. A bare "code" is not one: "PIN code", "ZIP code", "Referral
code" and "Promo code" are ordinary questions. Seen live (TurboHire): a placeholder-only
``type=number`` box, "Enter the 6 digit code sent to your Email Id"."""
_NOT_OTP_LABEL = re.compile(
    r"\b(?:pin|zip|postal|post|area|country|dial(?:ling)?|referral|promo|promotion|coupon|"
    r"discount|voucher|invite|invitation|employee|job|requisition)\s*code\b",
    re.IGNORECASE,
)
_PHONE_WORD = re.compile(r"\b(?:phone|mobile|telephone|cell|contact|whatsapp)\b", re.IGNORECASE)
_PHONE_NUMBER = re.compile(
    r"\b(?:phone|mobile|telephone|cell|contact|whatsapp)\s*(?:number|no\b|#)", re.IGNORECASE
)
_LABEL_CODE_WORD = re.compile(r"\bcode\b|\botp\b|pass ?code|one[- ]time", re.IGNORECASE)
_SENT_TO_PHONE = re.compile(
    r"(?:sent|texted|shared|delivered)\s+(?:to|on)\s+(?:your\s+)?(?:registered\s+)?"
    r"(?:phone|mobile|cell|whatsapp)",
    re.IGNORECASE,
)


def _phone_field(label: str) -> bool:
    """A phone-number field, not a code box: "Phone number (for verification)",
    "Mobile number for the 6 digit code". A code sent to the phone is still a code box:
    "Phone verification code", "Enter the OTP sent to your mobile number"."""
    if not _PHONE_WORD.search(label):
        return False
    if not _LABEL_CODE_WORD.search(label):
        return True
    return bool(_PHONE_NUMBER.search(label)) and not _SENT_TO_PHONE.search(label)


_OTP_INPUT_TYPES = frozenset({"", "text", "tel", "number", "password"})
_OTP_INPUTMODES = frozenset({"numeric", "decimal", "tel"})
_OTP_NUMERIC_TYPES = frozenset({"number"})
"""Input types that only take digits: a numeric box like ``inputmode=numeric`` (an
``<input type=number>`` has no ``maxLength``)."""
_OTP_MAX_LENGTH = 10


def _otp_box_refusal(facts: ElementFacts) -> str | None:
    """Why ``facts`` is not a one-time-code box (None when it is one), B4, SEC1.

    A code goes only into a single short input: ``autocomplete=one-time-code``, or an
    OTP-like label on a numeric or short (at most 10 characters) input. Never a textarea,
    a rich-text box or a long text field, where an employer's question ("enter the code we
    emailed you") would carry the member's sign-in code to whoever reads the answers."""
    if facts.tag != "input" or facts.multiline or facts.type not in _OTP_INPUT_TYPES:
        return "not a one-time-code box: codes go only into a single short input"
    if "one-time-code" in facts.autocomplete:
        return None
    short = 0 < facts.max_length <= _OTP_MAX_LENGTH
    numeric = facts.inputmode in _OTP_INPUTMODES or facts.type in _OTP_NUMERIC_TYPES
    label = facts.name
    if (
        _OTP_LABEL.search(label)
        and not _NOT_OTP_LABEL.search(label)
        and not _phone_field(label)
        and (numeric or short)
    ):
        return None
    return (
        "not a one-time-code box: no one-time-code autocomplete, or a code label on a short field"
    )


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
    naukri: NaukriMeter | None = None
    """Charges and paces every page and action on naukri.com, and Apply clicks there."""
    otp_sender_domains: tuple[str, ...] = ()
    module: ModuleName = ModuleName.APPLY
    clock: Callable[[], datetime] = _utc_now
    notify: Callable[[Notification], Awaitable[object]] | None = None
    """Alerts the member (the handoff: a check to solve in the visible window)."""
    texts: TextCodes | None = None
    """The member's text-message readers (phone codes, opt-in); None: no sms channel."""
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    """Waits (an authenticator code about to expire is typed fresh)."""
    live: LivePublisher | None = None
    """The console's live view: each action's name, outcome and host (never a value)."""


@dataclass(slots=True)
class _Ref:
    handle: ElementHandle
    frame: Frame


@dataclass(slots=True)
class _HeldSubmit:
    """A pressed Submit waiting for :meth:`GatedSession.settle_submit`."""

    auth: Authorization
    target: str
    facts: ElementFacts
    evidence: list[EvidenceRef]
    detail: str
    confirmation: Confirmation | None = None
    """A confirmation an action showed while held (the site's last question's Save)."""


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
            paths=path_pins_for_job(job.apply_url),
        )
        self._endpoints = tuple(
            re.compile(p, re.IGNORECASE) for p in settings.extra_submission_endpoints
        )
        self._tenant_hosts = dict(settings.tenant_path_hosts)
        apply_tenant = tenant_of(job.apply_url, self._tenant_hosts)
        self._tenants: dict[str, str] = (
            {apply_tenant.family: apply_tenant.name} if apply_tenant is not None else {}
        )
        """The job's own tenant per multi-tenant ATS family, from the apply URL."""
        self._lock = asyncio.Lock()
        self._pages: set[Page] = {page}
        self._popups: list[Page] = []
        self._shown: list[Page] = [page]
        """The job's page and each tab it followed since, oldest first."""
        self._down: str | None = None
        """The host that sent the browser to its platform's maintenance page."""
        self._refs: dict[str, _Ref] = {}
        self._choices: dict[str, tuple[str, list[str]]] = {}
        """Label and options of each choice field in the last ``observe``, by ref."""
        self._gate_open = False
        self._held: _HeldSubmit | None = None
        """A Submit pressed with :meth:`begin_submit` whose outcome is not recorded yet:
        the site asks its questions after the press (Naukri). While held, the job's own
        submission endpoint may carry the answers; clicks stay gated."""
        self._blocked_navigations: list[str] = []
        self._refused_links: list[str] = []
        self._pickers_opened = 0
        """File pickers a page opened; one is answered only by an upload."""
        self._account_in_use: PortalAccount | None = None
        self._blocked_submissions: list[str] = []
        self._submit_responses: list[tuple[str, int]] = []
        """(host, HTTP status) of each submission request answered since the press."""
        self._press_writes = 0
        """Requests that could carry data (POST, PUT...) to any host since the press."""
        self._blocked_writes: list[str] = []
        self._write_window: str | None = None
        self._dry_run_stop: str | None = None
        self._known: KnownValues | None = None
        self._untraced: list[str] = []
        self._status: ApplyStatus | None = None
        self._secret_values: set[str] = set()
        self._mask_selectors: set[str] = set()
        self._shot: tuple[str, float] | None = None  # (url, image px per CSS px)
        self._otp_reads: dict[str, int] = {}
        self._form_seen_at: dict[str, datetime] = {}
        self._noop_key: tuple[str, ...] | None = None
        self._noop_repeats = 0
        self._last_status: int | None = None
        self._evidence_fp: dict[EvidenceKind, str] = {}
        self._confirmations = ConfirmationTracker(job.portal)
        self._closed = False
        self._blank = False
        self._tasks: set[asyncio.Future[None]] = set()
        self._cdp_sessions: list[CDPSession] = []
        self.trace: list[TraceEntry] = []
        """The masked step trace of this session (BF3, X6)."""

    # ------------------------------------------------------------------ lifecycle

    @classmethod
    async def open(
        cls, context: BrowserContext, job: ApplyJob, deps: SessionDeps, *, page: Page | None = None
    ) -> GatedSession:
        """Open a new page in ``context`` for ``job`` (or use the new ``page`` given) and
        install the gate."""
        page = page if page is not None else await context.new_page()
        session = cls(context, page, job, deps)
        await session._install()
        return session

    async def _install(self) -> None:
        self._page.set_default_timeout(self._settings.action_timeout_ms)
        self._page.set_default_navigation_timeout(self._settings.navigation_timeout_ms)
        await self._context.route("**/*", self._route)
        await self._bypass_service_workers(self._page)
        self._page.on("popup", self._on_popup)
        self._page.on("request", self._on_request)
        self._page.on("response", self._on_response)
        self._page.on("download", self._on_download)
        self._page.on("filechooser", self._on_file_chooser)
        self._page.on("framenavigated", self._on_frame_navigated)

    async def _bypass_service_workers(self, page: Page) -> None:
        """CDP mode: the worker's existing context cannot be created with
        ``service_workers="block"`` (the runtime does that for its own contexts), so
        this page's requests skip any service worker instead and reach the gate's routes
        with their frame (S3). Requests a worker makes itself stay frameless and are
        handled fail-closed by :meth:`_route`."""
        if self._settings.mode is not BrowserMode.CDP:
            return
        try:
            cdp = await self._context.new_cdp_session(page)
            send = cast(
                "Callable[[str, dict[str, object] | None], Awaitable[object]]",
                cdp.send,  # pyright: ignore[reportUnknownMemberType]
            )
            await send("Network.enable", None)  # the bypass needs Network on this session
            await send("Network.setBypassServiceWorker", {"bypass": True})
        except PlaywrightError as exc:
            _log.warning("could not bypass service workers: %s", exc.message[:120])
            return
        self._cdp_sessions.append(cdp)

    async def close(self) -> None:
        """Remove the gate's routes and close this session's pages."""
        if self._closed:
            return
        self._closed = True
        held, self._held = self._held, None
        if held is not None:
            # A Submit pressed with begin_submit and never settled (the run failed in
            # between): it may have gone out, so it is unknown, never retried (BF2, R1).
            await self._unknown_after_error(held.auth)
        with contextlib.suppress(PlaywrightError):
            await self._context.unroute("**/*", self._route)
        for cdp in self._cdp_sessions:
            with contextlib.suppress(PlaywrightError):
                await cdp.detach()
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
        """``submitted``, ``submitted_unplanned`` or ``unknown`` once Submit happened;
        ``unknown`` while a pressed Submit is held (:meth:`begin_submit`): it may have
        gone out, so a caller that never settles it must not read "nothing pressed"."""
        if self._status is None and self._held is not None:
            return ApplyStatus.UNKNOWN
        return self._status

    @property
    def dry_run_stop(self) -> str | None:
        """The page where this dry run stopped because a step would have been sent (H4)."""
        return self._dry_run_stop

    @property
    def blank_page_seen(self) -> bool:
        """True when this session's last ``observe`` ran in the background (headless)
        browser on a loaded, pinned page (it has a title) that still showed nothing
        after the render wait. Engine-observed (S3); a later look that finds the page
        drawn clears it."""
        return self._blank

    @property
    def untraced_fields(self) -> list[str]:
        """Labels of the fields whose value was refused as untraced (QA1, BF11)."""
        return list(self._untraced)

    @property
    def refused_urls(self) -> list[str]:
        """Each top-level URL a navigation, redirect or popup was refused for, oldest
        first (page-chosen, untrusted; cut to 300 characters)."""
        return list(dict.fromkeys(self._blocked_navigations))

    @property
    def refused_hosts(self) -> list[str]:
        """Each host a top-level navigation or redirect was refused for, oldest first,
        then each host a link click was refused for when that host is where an apply
        flow goes (the employer's tenant on a hiring platform, or a domain with the
        employer's name). The browser's own record; the ``site_not_allowed`` park names
        one (ADR-0005)."""
        hosts: list[str] = []
        for url in [*self._blocked_navigations, *self._refused_links]:
            host = host_of(url)
            if host and host not in hosts:
                hosts.append(host)
        return hosts

    def _note_refused_link(self, href: str) -> None:
        """Keep a refused link's host when an apply flow would go there (see
        :attr:`refused_hosts`); any other link (a policy page, social media) is not
        a reason the job stopped."""
        host = host_of(href)
        apply_host, company = host_of(self._job.apply_url), self._job.posting.company
        if host and (on_job_platform(host) or same_owner(host, apply_host, company)):
            self._refused_links.append(href[:300])

    def _note_platform_frame(self, frame: Frame) -> None:
        """Keep an unpinned child frame as a refused host when a pinned page embeds it
        and it is the employer's tenant on a hiring platform. Seen live: an iCIMS
        application embedded in the employer's careers page was invisible to the run;
        now the job parks ``site_not_allowed`` for that exact host, and approve-once
        (ADR-0005) can allow it. Other frames (analytics, video) are ignored."""
        parent = frame.parent_frame
        if parent is None or not self._pin.allows_url(parent.url):
            return
        url = frame.url[:300]
        host = host_of(url)
        # Also a domain with the employer's name: seen live, a MyNextHire careers page on
        # ``*.mynexthire.io`` shows its job in a ``*.mynexthire.com`` frame, and the run
        # saw only a logo.
        apply_host = host_of(self._job.apply_url)
        if not (on_job_platform(host) or same_owner(host, apply_host, self._job.posting.company)):
            return
        if url not in self._refused_links:
            self._refused_links.append(url)

    def _account_host(self, host: str) -> str:
        """Where the account for a sign-in on ``host`` is kept. An employer with a whole
        domain of its own keeps one account under that domain for every step of its
        sign-in: the e-mail typed on ``passport.example.jobs`` (for a job on
        ``www.example.jobs``) and the password on an allowed ``example.dev`` are one
        account (``example.jobs``), created and confirmed once. A sign-in on the apply
        host itself, or on a job platform's tenant, keeps the page's host."""
        apply_host = host_of(self._job.apply_url)
        employer = employer_domain(apply_host) if apply_host else None
        if self._job.approved_hosts:
            site = employer or apply_host
            if site and any(host_matches(host, a) for a in [site, *self._job.approved_hosts]):
                return site
        if employer and host != apply_host and host_matches(host, employer):
            return employer  # the employer's own sign-in subdomain
        return host

    def require_traced_answers(self, known: KnownValues) -> None:
        """Refuse every ``act`` value ``known`` cannot trace (tier-2 runs, QA1, S2)."""
        self._known = known

    @property
    def evidence(self) -> list[EvidenceRef]:
        """Evidence captured so far."""
        return list(self._deps.evidence.refs)

    @property
    def page(self) -> Page:
        """The current page (engine-internal use and tests only)."""
        return self._page

    # ------------------------------------------------------------------ routing

    async def _owns(self, request: Request) -> bool | None:
        """True for a request of this session's pages, False for another page's, and
        None when no frame says whose it is: a service worker's request (a page's fetch
        it relays, or its own) or a popup's first navigation. The gate treats those as
        its own and fails closed (S3, H4): pinning, the closed-gate submission block,
        the dry-run write block and the ``live`` switch all apply."""
        try:
            if request.service_worker is not None:
                return None
            page = request.frame.page
        except PlaywrightError:
            return None
        if page in self._pages:
            return True
        try:
            opener = await page.opener()
        except PlaywrightError:
            return None
        if opener is not None and opener in self._pages:
            self._pages.add(page)
            return True
        return False

    def _is_top(self, request: Request, owned: bool | None) -> bool:
        """A top-level navigation (pinned like ``goto``). A frameless navigation counts
        as one: it is a popup's first page or a navigation a service worker fetches."""
        try:
            if not request.is_navigation_request():
                return False
            if owned is None:
                return True
            return request.frame.parent_frame is None
        except PlaywrightError:
            return True

    async def _route(self, route: Route, request: Request) -> None:
        url = request.url
        try:
            owned = await self._owns(request)
            if owned is False:
                await route.fallback()
                return
            top = self._is_top(request, owned)
            scheme = urlsplit(url).scheme.lower()
            # "aborted" cancels a navigation without replacing the page by an error page.
            code = "aborted" if top else "blockedbyclient"
            if top and not self._pin.allows_url(url):
                if _maintenance_page(url):  # the site is down, not a site to allow
                    self._down = self._down or host_of(self._page.url) or host_of(url)
                    await route.abort(code)
                    return
                self._blocked_navigations.append(url[:300])
                _log.info("blocked off-domain navigation to %s", host_of(url))
                await route.abort(code)
                return
            if scheme in {"http", "https"} and not self._pin.reachable(host_of(url)):
                await route.abort(code)
                return
            if (
                not self._gate_open
                and self._held is None
                and is_submission_request(request.method, url, self._endpoints)
            ):
                self._blocked_submissions.append(url[:300])
                _log.info("blocked submission request to %s (gate closed)", host_of(url))
                await route.abort(code)
                return
            if self._blocks_write(request):
                self._blocked_writes.append(url[:300])
                _log.info("dry run: blocked a %s to %s", request.method, host_of(url))
                await route.abort(code)
                return
            await route.continue_()
        except PlaywrightError:
            return

    def _blocks_write(self, request: Request) -> bool:
        """Dry run (H4), and a run held for the member's approval (H6), which runs as a
        dry run: no write request outside an act; inside one, only the field writes of
        typing, choosing and uploading (XHR autosave, an upload) and never a form post
        or anything a click on a control sends. No step of the form is ever sent, so
        neither a control the gate missed nor a "Next" that finishes the application
        can submit; the run stops ready at the first step it would have sent."""
        if not self._job.dry_run or self._gate_open:
            return False
        if request.method.upper() in _READ_METHODS:
            return False
        if self._write_window != _FIELDS_WINDOW:
            return True
        try:
            return request.is_navigation_request()
        except PlaywrightError:
            return True

    def _on_download(self, download: Download) -> None:
        """Never keep a file a page pushes (S4: never install software from a page)."""
        _log.info("cancelled a download from %s", host_of(download.url))
        task = asyncio.ensure_future(download.cancel())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_file_chooser(self, chooser: FileChooser) -> None:
        """Count a file picker a page opened. With this listener the browser shows no
        picker of its own (seen live: a click on Cutshort's "Upload resume" opened the
        system's file dialog in the member's visible window, and nothing was chosen);
        the click tells the model to upload instead (see :meth:`_act`)."""
        del chooser
        self._pickers_opened += 1

    def _on_popup(self, popup: Page) -> None:
        self._pages.add(popup)
        self._popups.append(popup)
        if self._settings.mode is BrowserMode.CDP:
            task = asyncio.ensure_future(self._bypass_service_workers(popup))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _off_pin(self, url: str) -> bool:
        """True for an http(s) page outside the pin (or unreachable with ``live`` off)."""
        scheme = urlsplit(url).scheme.lower() if url else ""
        return scheme in {"http", "https"} and not self._pin.allows_url(url)

    def _on_frame_navigated(self, frame: Frame) -> None:
        """S3: routes never see the hops of a redirect, so a pinned URL that redirects
        elsewhere commits an unpinned page. Note it; :meth:`_leave_off_pin` leaves it."""
        try:
            if frame.parent_frame is not None:
                return
            url = frame.url
        except PlaywrightError:
            return
        if self._off_pin(url):
            self._blocked_navigations.append(url[:300])
            _log.info("main frame committed an off-domain page %s (redirect)", host_of(url))

    async def _leave_off_pin(self) -> None:
        """S3 backstop for redirects: when the main frame shows a page outside the pin,
        leave it at once (``about:blank``); nothing on it is read, trusted or acted on."""
        url = self._page.url
        if not self._off_pin(url):
            return
        if not self._blocked_navigations or self._blocked_navigations[-1] != url[:300]:
            self._blocked_navigations.append(url[:300])
        _log.info("left an off-domain page on %s", host_of(url))
        with contextlib.suppress(PlaywrightError):
            await self._page.goto("about:blank", wait_until="commit")

    def _trusted(self, documents: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Only pinned http(s) documents may show a confirmation (BF2, S3): a page an
        attacker's redirect reached can never mark a job submitted or spend its key."""
        return [
            (url, text)
            for url, text in documents
            if urlsplit(url).scheme.lower() in {"http", "https"} and self._pin.allows_url(url)
        ]

    def _on_request(self, request: Request) -> None:
        """Count requests that could carry the application while Submit is pressed."""
        try:
            if self._gate_open and request.method.upper() not in _READ_METHODS:
                self._press_writes += 1
        except PlaywrightError:
            return

    def _on_response(self, response: Response) -> None:
        try:
            request = response.request
            if request.is_navigation_request() and request.frame == self._page.main_frame:
                self._last_status = response.status
            if (self._gate_open or self._held is not None) and is_submission_request(
                request.method, response.url, self._endpoints
            ):
                self._submit_responses.append((host_of(response.url), response.status))
        except PlaywrightError:
            return

    def _site_refusal(self) -> tuple[int, str] | None:
        """The HTTP status and meaning of a site's refusal of the pressed application,
        when every submission request since the press came back refused on a site whose
        refusal codes are known (:data:`_SITE_REFUSALS`); None when any succeeded, none
        was seen, or the site is another one. Engine-observed, never page text."""
        seen = self._submit_responses
        if not seen:
            return None
        for host, status in seen:
            meanings = next((m for s, m in _SITE_REFUSALS.items() if host_matches(host, s)), None)
            if meanings is None or status not in meanings:
                return None
        status = seen[-1][1]
        host = seen[-1][0]
        meanings = next(m for s, m in _SITE_REFUSALS.items() if host_matches(host, s))
        return status, meanings[status]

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
                self._shown.append(popup)
                popup.on("popup", self._on_popup)
                popup.on("request", self._on_request)
                popup.on("response", self._on_response)
                popup.on("download", self._on_download)
                popup.on("filechooser", self._on_file_chooser)
                popup.on("framenavigated", self._on_frame_navigated)
                switched = True
            else:
                with contextlib.suppress(PlaywrightError):
                    await popup.close()
        return switched

    async def _back_from_closed(self) -> None:
        """When the page shown was closed (a followed tab that closed itself, or the member
        closed it), go back to the newest page of this job still open. Seen live: a
        sign-up tab went away and every later call failed as an engine error. Parks when
        none is left."""
        if not self._page.is_closed():
            return
        back = next((p for p in reversed(self._shown) if not p.is_closed()), None)
        if back is not None:
            self._page = back
            return
        info = Parked(
            ParkReason.OTHER,
            "the job's browser tab was closed before the application was finished",
            action="run the job again, or apply by hand",
            step="apply",
        )
        if self._deps.events is not None:
            await self._deps.events.parked(self._job, info.info)
        raise info

    async def _check_down(self) -> None:
        """Park a job whose site sent the browser to its platform's maintenance page
        (see :data:`_MAINTENANCE_PAGES`): the site is down for now, nothing to allow."""
        if self._down is None:
            return
        info = Parked(
            ParkReason.OTHER,
            f"{self._down} is down for maintenance (it sent the browser to its hiring "
            "platform's maintenance page)",
            action="try the job again later, or apply by hand",
            step="apply",
        )
        if self._deps.events is not None:
            await self._deps.events.parked(self._job, info.info)
        raise info

    # ------------------------------------------------------------------ helpers

    async def _guard(self) -> None:
        policy = self._deps.policy
        if await policy.kill_switch.is_engaged(self.member_id):
            raise KillSwitchEngaged("browser session stopped")
        reason = await policy.paused_reason(self.member_id, self._deps.module)
        if reason is not None:
            raise ModulePaused(self._deps.module.value, reason.value)
        await self._back_from_closed()

    async def _state(self) -> PageState:
        """The main frame's state merged with every pinned child frame's (BF2, BF5). A
        main frame a redirect took off the pin is left first (S3)."""
        await self._leave_off_pin()
        main = await self._main_state()
        children: list[PageState] = []
        limit = max(0.5, self._settings.settle_timeout_ms / 1000)
        for frame in self._page.frames:
            if frame == self._page.main_frame:
                continue
            if not self._pin.allows_url(frame.url):
                self._note_platform_frame(frame)
                continue
            try:
                raw: object = await asyncio.wait_for(
                    frame.evaluate(PAGE_JS, self._settings.max_text_chars), timeout=limit
                )
            except (PlaywrightError, TimeoutError):
                continue  # detached or still loading: the next state read sees it
            children.append(page_state_from_js(raw))
        return main.with_frames(children)

    async def _main_state(self) -> PageState:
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
        """Charge a page or action to the site's daily budget, paced (LinkedIn, Naukri)."""
        meter = self._deps.linkedin
        if meter is not None and self._is_linkedin(url):
            await meter.spend(self._deps.module, what=what)
        naukri = self._deps.naukri
        if naukri is not None and is_naukri_host(host_of(url)):
            try:
                await naukri.spend(self._deps.module, what=what)
            except NaukriBudgetExhausted:
                if self._held is None:
                    raise
                # The application already went out at Apply: its questions are finished
                # even past the day's action budget (charged up to here). The kill switch
                # and a pause still stop them.

    async def _check_walls(self, state: PageState, *, status: int | None = None) -> None:
        linkedin = self._is_linkedin(state.url)
        naukri = is_naukri_host(host_of(state.url))
        signal = detect_wall(
            state.url,
            state.text,
            status=status,
            markers=state.markers,
            linkedin=linkedin,
            naukri=naukri,
        )
        if signal is None:
            return
        self._trace("wall", detail=f"{signal.kind.value}: {signal.detail}", url=state.url)
        if not linkedin and not naukri and await self._handoff(signal, state):
            return  # the member solved it in the visible window
        meter = self._deps.linkedin
        try:
            if signal.kind is WallKind.ACCOUNT_WARNING and linkedin and meter is not None:
                await meter.report_warning(signal.detail)
            if naukri and self._deps.naukri is not None and signal.kind in _NAUKRI_PAUSES:
                # S7: a CAPTCHA, block or warning on Naukri pauses applying there.
                await self._deps.naukri.report_warning(signal.detail)
            raise_for_wall(signal, source=host_of(state.url) or "portal")
        except Parked as exc:
            if self._deps.events is not None:
                await self._deps.events.parked(self._job, exc.info)
            raise

    async def _handoff(self, signal: WallSignal, state: PageState) -> bool:
        """BF5 handoff: in a visible window, alert the member and wait up to
        ``handoff_wait_seconds`` for them to solve a CAPTCHA, a bot check or a sign-in
        wall in the window themselves. True once the page no longer shows a wall. The
        engine never solves or works around it; the kill switch still stops the wait.
        Never for LinkedIn (S7: its warnings pause everything)."""
        wait = self._settings.handoff_wait_seconds
        if (
            self._settings.headless
            or wait <= 0
            or signal.kind not in _HANDOFF_WALLS
            or self._deps.notify is None
        ):
            return False
        host = host_of(state.url) or "the site"
        posting = self._job.posting
        minutes = max(1, round(wait / 60))
        # A headless member's fallback window waits out of the way: show it first.
        await show_window(self._context, self._page)
        try:
            await self._deps.notify(
                Notification(
                    member_id=self.member_id,
                    kind=NotificationKind.ACTION_NEEDED,
                    priority=Priority.HIGH,
                    title=f"Solve the check on {host} in the SnoozeHire window",
                    body=(
                        f"{posting.company}: {posting.title}. The page shows a "
                        f"{signal.kind.value.replace('_', ' ')}. Solve it in the open browser "
                        f"window within {minutes} minute(s) and the engine carries on; "
                        "otherwise the job waits in Needs attention."
                    ),
                    opportunity_id=self.opportunity_id,
                    dedupe_key=f"handoff:{self.opportunity_id}:{host}:{signal.kind.value}",
                )
            )
        except Exception:  # an alert that fails to send ends the wait at once
            _log.warning("handoff alert for %s could not be sent", host)
            return False
        self._trace("handoff", detail=f"waiting {wait}s for the member", url=state.url)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while loop.time() < deadline:
            await asyncio.sleep(_HANDOFF_POLL_S)
            await self._guard()  # the kill switch or a pause ends the wait
            now = await self._state()
            if detect_wall(now.url, now.text, markers=now.markers) is None:
                self._trace("handoff", outcome="ok", detail="solved by the member", url=now.url)
                return True
        self._trace("handoff", outcome="timeout", detail=f"not solved in {wait}s", url=state.url)
        return False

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
        scrub = self._scrub
        if self._deps.live is not None:
            # Only the action's name, its outcome and the page's host (never a value).
            with contextlib.suppress(Exception):
                self._deps.live(action, outcome, host_of(url or self._page.url))
        self.trace.append(
            TraceEntry(
                at=self._deps.clock().isoformat(),
                action=action,
                target=scrub(target),
                selector=scrub(facts.stable_selector) if facts else "",
                label=scrub(facts.name[:200]) if facts else "",
                value_hint=value_hint,
                url=scrub(url or self._page.url)[:500],
                outcome=outcome,
                detail=scrub(detail)[:300],
            )
        )

    # ------------------------------------------------------------------ secrets in outputs

    def _secret_forms(self) -> list[str]:
        """Every typed secret plus its URL-encoded forms, longest first."""
        forms: set[str] = set()
        for secret in self._secret_values:
            if len(secret) < 4:
                continue
            forms.update({secret, quote(secret, safe=""), quote_plus(secret)})
        return sorted(forms, key=len, reverse=True)

    def _scrub(self, text: str) -> str:
        """Replace every typed secret in a model-facing string (SEC1, B4)."""
        if not text or not self._secret_values:
            return text
        for secret in self._secret_forms():
            if secret in text:
                text = text.replace(secret, _MASK)
        return text

    def _scrub_json(self, value: object) -> object:
        if isinstance(value, str):
            return self._scrub(value)
        if isinstance(value, list):
            return [self._scrub_json(v) for v in cast("list[object]", value)]
        if isinstance(value, dict):
            items = cast("dict[object, object]", value).items()
            return {k: self._scrub_json(v) for k, v in items}
        return value

    def _add_link_secrets(self, url: str) -> None:
        """The token-like parts of a verification link are secrets (B4): URLs shown to the
        model afterwards keep their host and path but read ``token=[secret]``."""
        try:
            parts = urlsplit(url)
        except ValueError:
            self._secret_values.add(url)
            return
        for values in parse_qs(parts.query).values():
            self._secret_values.update(v for v in values if len(v) >= 6)
        self._secret_values.update(
            seg
            for seg in parts.path.split("/")
            if len(seg) >= 16 or (len(seg) >= 8 and any(c.isdigit() for c in seg))
        )
        if len(parts.fragment) >= 6:
            self._secret_values.add(parts.fragment)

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
            locator = self._page.locator(target)
            if await locator.count() > 1:
                # Seen live (LinkedIn): two "Easy Apply" buttons, a hidden copy first; the
                # click went to it and failed. With several matches, the first visible one.
                visible = self._page.locator(f"{target} >> visible=true")
                if await visible.count():
                    locator = visible
            handle = await locator.first.element_handle(timeout=self._settings.action_timeout_ms)
        except PlaywrightError:
            return None
        return handle, self._page.main_frame

    async def _facts(self, handle: ElementHandle) -> ElementFacts:
        raw: object = await handle.evaluate(FACTS_JS)
        return facts_from_js(raw)

    def _refuse(self, code: GateRefusalCode, detail: str) -> ActOutput:
        self._trace("refused", outcome=code.value, detail=detail)
        return ActOutput(
            ok=False,
            refused=code,
            detail=self._scrub(detail),
            url=self._scrub(self._page.url),
            page_changed=False,
        )

    def _mask_locators(self) -> list[Locator]:
        selectors = {
            "input[type=password]",
            _OTP_MASK,
            f"[{_SHOT_MASK_ATTR}]",
            *self._mask_selectors,
        }
        return [self._page.locator(s) for s in sorted(selectors)]

    # ------------------------------------------------------------------ ApplySession

    async def current_url(self) -> str:
        """The page URL now."""
        return self._page.url

    async def html(self) -> str:
        """The current page HTML (untrusted, S3); never an off-pin page's."""
        await self._leave_off_pin()
        for _ in range(_CONTENT_TRIES - 1):
            try:
                return await self._page.content()
            except PlaywrightError as exc:
                # A redirect or script navigation mid-read: wait for it to land and
                # read again instead of failing the whole job workflow.
                if "is navigating" not in str(exc):
                    raise
                with contextlib.suppress(PlaywrightError):
                    await self._page.wait_for_load_state("domcontentloaded", timeout=5000)
            await self._leave_off_pin()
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
                await self._check_down()
                if len(self._blocked_navigations) > before:
                    raise DomainNotAllowed(host_of(self._blocked_navigations[-1])) from exc
                if self._settings.headless and _REFUSES_HEADLESS.search(exc.message):
                    # BF5, §5.3: some sites drop the background browser's connection. It
                    # is never disguised to get past that: the session factory opens the
                    # job again in the standard, visible browser when it can, else the job
                    # waits for the member instead of retrying into the same refusal.
                    raise HeadlessRefused(
                        ParkReason.BOT_WALL,
                        f"{host_of(url)} refused the background (headless) browser",
                        action="apply by hand, or run the console without --headless",
                        step="apply",
                    ) from exc
                raise AdapterError(
                    "browser", FailureKind.RETRIABLE, f"navigation failed: {exc.message[:200]}"
                ) from exc
            if len(self._blocked_navigations) == before:
                # Seen live: forms.gle answers 200 and its page script moves on to
                # docs.google.com after loading. The gate refused that move, and the run
                # was left on a blank page with no word why. Wait (bounded) for the load
                # so such a move counts as the redirect it is.
                await self._settle()
            await self._leave_off_pin()  # a pinned URL that redirected elsewhere (S3)
            await self._check_down()
            if len(self._blocked_navigations) > before:
                raise DomainNotAllowed(host_of(self._blocked_navigations[-1]))
            status = response.status if response is not None else None
            state = await self._state()
            if self._off_pin(state.url):
                # Seen live: a Google Form moved on to Google's sign-in just after the
                # check above, and the run sat on a blank page with no word why.
                await self._leave_off_pin()
                raise DomainNotAllowed(host_of(self._blocked_navigations[-1]))
            # A GET the engine chose cannot submit anything: whatever confirmation-like
            # text or URL the page shows now is known, so only a new one counts later.
            self._confirmations.absorb(self._trusted(state.documents))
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
            nodes, truncated = await self._snapshot(request, state)
            building = urlsplit(state.url).scheme.lower() in _SHOT_SCHEMES
            if not nodes and building and self._settings.render_wait_ms:
                # Seen live on Phenom career sites: the page keeps its body hidden until
                # its scripts have built it, and a model that looked three times in five
                # seconds parked the job as blank. Wait (bounded) for it to show.
                loop = asyncio.get_running_loop()
                deadline = loop.time() + self._settings.render_wait_ms / 1000
                while not nodes and loop.time() < deadline:
                    await asyncio.sleep(_RENDER_POLL_S)
                    state = await self._state()
                    nodes, truncated = await self._snapshot(request, state)
                await self._backstop(state)
                await self._check_walls(state)
            # Seen live on Phenom career sites in the background browser: the document
            # loads (it has a title) but nothing ever shows. The engine's own record of
            # that, so the job can be tried once in the visible window (BF5, S3).
            self._blank = (
                building
                and not nodes
                and self._settings.headless
                and bool(state.title.strip())
                and self._pin.allows_url(state.url)
            )
            self._trace("observe", detail=f"{len(nodes)} nodes")
            return ObserveOutput(
                url=self._scrub(state.url),
                title=self._scrub(state.title)[:300],
                nodes=nodes,
                truncated=truncated,
            )

    async def _snapshot(
        self, request: ObserveInput, state: PageState
    ) -> tuple[list[SnapshotNode], bool]:
        """Collect the main frame and every pinned child frame, with fresh refs."""
        for ref in self._refs.values():
            with contextlib.suppress(PlaywrightError):
                await ref.handle.dispose()
        self._refs.clear()
        self._choices.clear()
        nodes: list[SnapshotNode] = []
        truncated = False
        for frame in self._page.frames:
            if frame != self._page.main_frame and not self._pin.allows_url(frame.url):
                continue
            remaining = request.max_nodes - len(nodes)
            if remaining <= 0:
                truncated = True
                break
            review = is_review_step(state.headings_for(frame.url))
            frame_nodes, frame_truncated = await self._collect(frame, remaining, review, len(nodes))
            nodes.extend(frame_nodes)
            truncated = truncated or frame_truncated
        return nodes, truncated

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
            verdict = self._classify(raw.facts, review)
            value = raw.value
            masked = (
                raw.otp
                or raw.facts.password
                or (raw.facts.stable_selector and raw.facts.stable_selector in self._mask_selectors)
            )
            if value and masked:
                value = _MASK
            node = SnapshotNode(
                ref=ref,
                role=raw.role[:50],
                name=self._scrub(raw.name[:200]),
                value=self._scrub(value) if value else value,
                required=raw.required,
                disabled=raw.disabled,
                checked=raw.checked,
                options=[self._scrub(o) for o in raw.options[:300]],
                depth=raw.depth,
                submit_like=verdict.submit_like,
            )
            nodes.append(node)
            if node.options:
                self._choices[ref] = (node.name, list(node.options))
        return nodes, truncated

    def field_choices(self, ref: str) -> tuple[str, list[str]] | None:
        """The label and options the last ``observe`` showed for ``ref``, or None.

        Seen live: a model asks ``lookup_answer`` about a dropdown by its ref without
        copying its options, so the member's answer cannot be matched to one. The engine
        hands them over from its own snapshot (the same scrubbed text the model saw)."""
        return self._choices.get(ref)

    async def observe_screenshot(self, request: ObserveScreenshotInput) -> ObserveScreenshotOutput:
        """A small JPEG of the viewport, or of one element, for the model (S3, SEC1).

        Gated like :meth:`observe`; it captures only a pinned http(s) page, blanks out
        password and one-time-code fields, fields that took a secret and every frame
        from another site, and captures nothing while a typed secret shows as page text.
        Raises :class:`GateRefused` when it may not capture."""
        async with self._lock:
            await self._guard()
            state = await self._state()
            await self._backstop(state)
            await self._check_walls(state)
            url = self._page.url
            scheme = urlsplit(url).scheme.lower() if url else ""
            if scheme not in _SHOT_SCHEMES or not self._pin.allows_url(url):
                raise GateRefused(
                    GateRefusalCode.OFF_DOMAIN_NAVIGATION,
                    "the page is not on the job's pinned hosts; nothing was captured",
                )
            if self._secret_shown(state):
                raise GateRefused(
                    GateRefusalCode.GATE_CLOSED,
                    "a secret typed on this page shows as page text; nothing was captured",
                )
            handle: ElementHandle | None = None
            if request.target is not None:
                resolved = await self._resolve(request.target)
                if resolved is None or not self._pin.allows_url(resolved[1].url):
                    raise GateRefused(
                        GateRefusalCode.UNKNOWN_TARGET, "no such element; observe again"
                    )
                handle = resolved[0]
            masks = await self._shot_masks()
            try:
                if handle is None:
                    raw = await self._page.screenshot(
                        type="png", scale="css", mask=masks, timeout=_SCREENSHOT_TIMEOUT_MS
                    )
                else:
                    raw = await handle.screenshot(
                        type="png", scale="css", mask=masks, timeout=_SCREENSHOT_TIMEOUT_MS
                    )
            except PlaywrightError as exc:
                raise AdapterError(
                    "browser",
                    FailureKind.RETRIABLE,
                    f"screenshot failed: {exc.message.splitlines()[0][:200]}",
                ) from exc
            shot = shrink(raw)
            if handle is None:
                self._shot = (url, shot.scale)
            self._trace(
                "observe_screenshot",
                target=request.target or "",
                detail=f"{shot.width}x{shot.height}, {len(shot.data)} bytes",
            )
            return ObserveScreenshotOutput(
                url=self._scrub(url),
                title=self._scrub(state.title)[:300],
                width=shot.width,
                height=shot.height,
                element=handle is not None,
                image_base64=base64.b64encode(shot.data).decode("ascii"),
            )

    def _secret_shown(self, state: PageState) -> bool:
        """True when a typed secret is in the page's visible text or title: masks cover
        fields, not text a page copied a secret into (SEC1)."""
        forms = self._secret_forms()
        texts = [state.title, *(text for _, text in state.documents)]
        return any(form in text for form in forms for text in texts)

    async def _shot_masks(self) -> list[Locator]:
        """Locators to blank in a model-facing screenshot, in every pinned frame: secret
        fields, plus the frame element of each frame from another site (S3)."""
        main = self._page.main_frame
        pinned: list[Frame] = []
        for frame in self._page.frames:
            if frame == main or self._pin.allows_url(frame.url):
                pinned.append(frame)
                continue
            with contextlib.suppress(PlaywrightError):
                element = await frame.frame_element()
                await element.evaluate("(e, a) => e.setAttribute(a, '')", _SHOT_MASK_ATTR)
        selectors = sorted(
            {"input[type=password]", _OTP_MASK, f"[{_SHOT_MASK_ATTR}]", *self._mask_selectors}
        )
        return [frame.locator(s) for frame in pinned for s in selectors]

    async def _point_target(self, request: ActInput) -> ElementHandle:
        """The element at ``click_at``'s point of the last full-page screenshot: the
        deepest one there (through shadow roots), never a frame or the page itself."""
        shot = self._shot
        if shot is None or shot[0] != self._page.url:
            raise _Refused(
                GateRefusalCode.UNKNOWN_TARGET,
                "click_at needs a full-page observe_screenshot of this page first",
            )
        scale = shot[1]
        point = [(request.x or 0) / scale, (request.y or 0) / scale]
        try:
            found = await self._page.main_frame.evaluate_handle(POINT_JS, point)
        except PlaywrightError:
            found = None
        element = found.as_element() if found is not None else None
        if element is None:
            raise _Refused(
                GateRefusalCode.UNKNOWN_TARGET,
                "no element at that point; take a new observe_screenshot",
            )
        tag = str(await element.evaluate("e => e.tagName.toLowerCase()"))
        if tag in _POINT_NOT_CONTROL:
            raise _Refused(
                GateRefusalCode.UNKNOWN_TARGET,
                f"that point is not a control (a {tag}); observe and act on a ref",
            )
        return element

    async def extract(self, request: ExtractInput) -> ExtractOutput:
        """Structured fields from the page, deterministically (no model)."""
        async with self._lock:
            await self._guard()
            await self._leave_off_pin()
            html = await self._page.content()
            self._trace("extract")
            out = extract_fields(html, request.json_schema)
            if not self._secret_values:
                return out
            data = cast("dict[str, object]", self._scrub_json(dict(out.data)))
            return out.model_copy(update={"data": data})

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
        if request.action is ActAction.CLICK_AT:
            # The element at the point, then exactly the path of an ordinary click: the
            # same Submit gate, link pinning, QA1 and dry-run write window (ADR-0005).
            point_handle = await self._point_target(request)
            request = request.model_copy(
                update={
                    "action": ActAction.CLICK,
                    "target": f"@{request.x},{request.y}",
                    "x": None,
                    "y": None,
                }
            )
            resolved: tuple[ElementHandle, Frame] | None = (point_handle, self._page.main_frame)
        else:
            resolved = await self._resolve(request.target or "")
        if resolved is None:
            raise _Refused(GateRefusalCode.UNKNOWN_TARGET, "no such element; observe again")
        handle, _frame = resolved
        target = request.target or ""
        facts = await self._facts(handle)
        if request.action in _TYPING:
            self._typing_pinned(facts)
        key = (request.action.value, target, request.value or "", str(request.artifact))
        if key == self._noop_key and self._noop_repeats >= self._settings.max_stuck_repeats:
            info = Parked(ParkReason.STUCK, f"{request.action.value} on {target} changed nothing")
            if self._deps.events is not None:
                await self._deps.events.parked(self._job, info.info)
            raise info
        before = await self._state()
        if await self._backstop(before):
            return ActOutput(
                ok=False,
                refused=GateRefusalCode.ALREADY_SUBMITTED,
                detail="BF2 backstop: an earlier action submitted the form",
                url=self._scrub(before.url),
                page_changed=False,
                confirmation_detected=True,
                submitted_unplanned=True,
            )
        # Rule 3 looks at the frame that owns the target (plus the main frame).
        review = is_review_step(before.headings_for(facts.frame_url))
        self._gate_check(request, facts, review_step=review)
        upload_path = self._upload_path(request) if request.action is ActAction.UPLOAD else None
        await self._charge_linkedin(self._page.url, request.action.value)
        nav_before = len(self._blocked_navigations)
        sub_before = len(self._blocked_submissions)
        writes_before = len(self._blocked_writes)
        step_click = (
            request.action is ActAction.CLICK and facts.is_button_like and is_step_control(facts)
        )
        fields_before = (await self._form_probe())[0] if step_click else None
        self._write_window = self._window_for(request, facts)
        pickers_before = self._pickers_opened
        new_tab = False
        if request.action is ActAction.CLICK:
            with contextlib.suppress(PlaywrightError):
                new_tab = bool(await handle.evaluate(_NEW_TAB_JS))
        try:
            error = await self._perform(request, handle, facts, upload_path, review)
            if self._settings.post_act_grace_ms:
                await asyncio.sleep(self._settings.post_act_grace_ms / 1000)
            await self._settle()
            if new_tab and error is None and not self._popups:
                # Seen live: the employer's ATS opened in a new tab only after the click
                # had settled; the tab was never followed and the run saw no change.
                with contextlib.suppress(PlaywrightError):
                    await self._page.wait_for_event(
                        "popup", timeout=self._settings.navigation_timeout_ms
                    )
            switched = await self._adopt_popups()
        finally:
            self._write_window = None
        await self._back_from_closed()
        await self._check_down()
        after = await self._state()
        hint = (
            f"<typed {len(request.value or '')} chars>"
            if request.action is ActAction.TYPE
            else (request.value or (request.artifact.value if request.artifact else ""))
        )
        unplanned = await self._backstop(after)
        blocked = self._blocked_since(nav_before, sub_before, writes_before)
        if blocked is not None and len(self._blocked_writes) > writes_before:
            # H4/H6: the dry run reached a step it would have sent; it ends here, ready.
            self._dry_run_stop = self._dry_run_stop or before.url
        if blocked is not None and not unplanned:
            self._trace(
                request.action.value,
                target=target,
                facts=facts,
                value_hint=hint,
                outcome="blocked",
            )
            raise _Refused(*blocked)
        conf_after = any(
            detect_confirmation(url, text, portal=self._job.portal) is not None
            for url, text in self._trusted(after.documents)
        )
        changed = switched or after.fingerprint != before.fingerprint
        if changed:
            self._noop_key, self._noop_repeats = None, 0
        else:
            self._noop_repeats = self._noop_repeats + 1 if key == self._noop_key else 1
            self._noop_key = key
        self._trace(
            request.action.value,
            target=target,
            facts=facts,
            value_hint=hint,
            url=after.url,
            outcome="error" if error else "ok",
            detail=error or ("submitted_unplanned" if unplanned else ""),
        )
        if not unplanned:
            await self._check_walls(after)
        self._note_form(after.url)
        navigated = switched or after.url != before.url
        note = ""
        if request.action is not ActAction.UPLOAD and self._pickers_opened > pickers_before:
            note = (
                "this control opened a file picker and nothing was chosen: to attach a "
                f"file, call act upload with target {target!r} (or the file input)"
            )
        blockers: list[str] = []
        if fields_before is not None and error is None and not unplanned and not navigated:
            fields_after, found = await self._form_probe()
            if fields_after == fields_before:  # still the same step: say what blocks it
                blockers = [self._scrub(b)[:200] for b in found]
        return ActOutput(
            ok=error is None,
            detail=self._scrub(
                error
                or ("BF2 backstop: the form was submitted by this action" if unplanned else note)
            ),
            url=self._scrub(after.url),
            navigated=navigated,
            page_changed=changed,
            confirmation_detected=conf_after,
            submitted_unplanned=unplanned,
            blockers=blockers,
        )

    async def _form_probe(self) -> tuple[list[str], list[str]]:
        """The step's visible fields and what the page marks missing or invalid (labels
        and its messages, never values); empty on any error."""
        try:
            raw: object = await self._page.evaluate(_FORM_PROBE_JS)
        except PlaywrightError:
            return [], []
        if not isinstance(raw, dict):
            return [], []
        data = cast("dict[str, object]", raw)
        return _strings(data.get("fields")), _strings(data.get("blockers"))

    def _blocked_since(
        self, nav_before: int, sub_before: int, writes_before: int
    ) -> tuple[GateRefusalCode, str] | None:
        """The refusal for a request the routes aborted during this act, if any."""
        if len(self._blocked_navigations) > nav_before:
            host = host_of(self._blocked_navigations[-1])
            return GateRefusalCode.OFF_DOMAIN_NAVIGATION, f"navigation to {host} is not pinned"
        if len(self._blocked_submissions) > sub_before:
            return (
                GateRefusalCode.GATE_CLOSED,
                "this control tried to submit; use submit_application",
            )
        if len(self._blocked_writes) > writes_before:
            return (
                GateRefusalCode.GATE_CLOSED,
                "dry run (H4): this action tried to send the form; nothing was sent and the "
                "dry run ends here, ready",
            )
        return None

    def _window_for(self, request: ActInput, facts: ElementFacts) -> str | None:
        """Which writes a dry run lets this act make (see :meth:`_blocks_write`): field
        actions may autosave or upload; a click on a control (a step button, a link in
        the form, anything scripted) may not write at all (H4, H6)."""
        if request.action is ActAction.CLICK and facts.is_button_like:
            return None
        return _FIELDS_WINDOW

    def _classify(self, facts: ElementFacts, review_step: bool) -> GateVerdict:
        return classify_control(
            facts,
            review_step=review_step,
            allow_step_advance_submit=self._settings.allow_step_advance_submit,
        )

    def _tenant_ok(self, url: str) -> bool:
        """False when ``url`` is on another company's tenant of the job's ATS (S3)."""
        tenant = tenant_of(url, self._tenant_hosts)
        if tenant is None:
            return True
        own = self._tenants.get(tenant.family)
        return own is None or own == tenant.name

    def _typing_pinned(self, facts: ElementFacts) -> None:
        urls = [self._page.url, facts.frame_url or self._page.url]
        if facts.form_action:
            urls.append(facts.form_action)  # an injected form posting elsewhere (S3)
        for url in urls:
            try:
                self._pin.check_typing(url)
            except DomainNotAllowed as exc:
                raise _Refused(GateRefusalCode.OFF_DOMAIN_TYPING, exc.message) from exc
            if not self._tenant_ok(url):
                raise _Refused(
                    GateRefusalCode.OFF_DOMAIN_TYPING,
                    f"{host_of(url)} shows another company's portal, not this job's",
                )

    def _gate_check(
        self, request: ActInput, facts: ElementFacts, *, review_step: bool
    ) -> GateVerdict | None:
        action = request.action
        verdict: GateVerdict | None = None
        if action in _CLICK_LIKE or (action is ActAction.UPLOAD and not facts.file_input):
            if facts.is_container:
                raise _Refused(
                    GateRefusalCode.UNKNOWN_TARGET,
                    f"a {facts.role} is not a control: act on the control inside it",
                )
            verdict = self._classify(facts, review_step)
            if verdict.submit_like:
                raise _Refused(
                    GateRefusalCode.SUBMIT_LIKE_CONTROL,
                    f"{facts.name[:80]!r} is a Submit control ({verdict.reason.value}); "
                    "only submit_application may press it",
                )
            href = facts.href or ""
            if href.lower().startswith(("http://", "https://")) and not self._pin.allows_url(href):
                self._note_refused_link(href)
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
        if action is ActAction.SELECT and facts.tag != "select" and not _is_dropdown(facts):
            raise _Refused(
                GateRefusalCode.UNKNOWN_TARGET, "not a select or dropdown; click the option"
            )
        self._answer_check(request, facts)
        return verdict

    def _answer_check(self, request: ActInput, facts: ElementFacts) -> None:
        """QA1, S2: in a model run every typed value, chosen option and ticked box must
        come from the member's contact details or a ``lookup_answer`` answer of this run
        (see :mod:`.values`); anything else is refused before it reaches the form."""
        known = self._known
        if known is None:
            return
        action = request.action
        if action is ActAction.TYPE:
            traced = known.traces_text(request.value or "")
        elif action is ActAction.SELECT:
            traced = known.traces_option(request.value or "")
        elif action in {ActAction.CLICK, ActAction.CHECK}:
            traced = self._choice_traced(known, facts)
        else:
            traced = True
        if not traced:
            # Seen live: a notice period looked up without the dropdown's options came
            # back "0 days", and "Immediate" was refused; with the options the lookup
            # answers with the option itself.
            choice = action is not ActAction.TYPE
            self._refuse_untraced(facts.name or request.target or "", choice=choice)

    @staticmethod
    def _choice_traced(known: KnownValues, facts: ElementFacts) -> bool:
        """A click or check that picks an answer (radio, checkbox, option) is traced."""
        kind = facts.type if facts.tag == "input" else ""
        if kind == "checkbox" or facts.role in {"checkbox", "switch", "menuitemcheckbox"}:
            return known.traces_checkbox(facts.name)
        if kind == "radio" or facts.role in _CHOICE_ROLES:
            return known.traces_option(facts.name)
        return True

    def _refuse_untraced(self, label: str, *, choice: bool = False) -> None:
        label = " ".join(label.split())[:120]
        self._untraced.append(label)
        how = (
            "call lookup_answer for the question with its field_type and every option "
            "shown (the answer is then the option to pick)"
            if choice
            else "call lookup_answer for the question"
        )
        raise _Refused(
            GateRefusalCode.UNTRACED_ANSWER,
            f"no saved answer or contact detail gives this value for {label!r}: {how}, "
            "or park_job as needs_answer; never guess (QA1)",
        )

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
        review: bool,
    ) -> str | None:
        limit = self._settings.action_timeout_ms
        try:
            match request.action:
                case ActAction.CLICK:
                    await self._click(handle, facts, review)
                case ActAction.TYPE:
                    value = request.value or ""
                    if _PLAIN_NUMBER.fullmatch(value.strip()):  # other text: as before
                        value = fit_to_length(value, facts.max_length)
                        if 0 < facts.max_length < len(value):
                            return f"type failed: {value!r} does not fit this field"
                    return await self._type(handle, value, review)
                case ActAction.SELECT if facts.tag == "select":
                    await self._select(handle, request.value or "")
                case ActAction.SELECT:
                    problem = await self._choose(handle, facts, request.value or "", review)
                    if problem is not None:
                        return problem
                case ActAction.CHECK | ActAction.UNCHECK:
                    await self._set_checked(
                        handle, facts, request.action is ActAction.CHECK, review
                    )
                case ActAction.UPLOAD:
                    if upload_path is None:
                        return "upload failed: no file"
                    if facts.file_input and not facts.visible:
                        await self._upload_hidden(handle, upload_path, review)
                    elif facts.file_input:
                        await handle.set_input_files(upload_path, timeout=limit)
                    else:
                        async with self._page.expect_file_chooser(timeout=limit) as chooser_info:
                            await self._safe_click(handle, review)
                        chooser = await chooser_info.value
                        await chooser.set_files(upload_path, timeout=limit)
                case ActAction.SCROLL:
                    await handle.scroll_into_view_if_needed(timeout=limit)
                    await self._page.mouse.wheel(0, 800)
                case ActAction.CLICK_AT:  # resolved to a CLICK in :meth:`_act`
                    return "click_at reached the browser unresolved"
        except PlaywrightError as exc:
            return f"{request.action.value} failed: {exc.message.splitlines()[0][:200]}"
        return None

    async def _upload_hidden(self, handle: ElementHandle, path: Path, review: bool) -> None:
        """Upload to a hidden file input the way a person does: through its visible
        trigger (see :data:`_UPLOAD_TRIGGERS_JS`), whose click opens the file picker
        for that input. Each click goes through the gate's own click (never Submit). A
        trigger that opens no picker has still done its part (shown the field, set the
        mode), so the file is then set on the input itself, as when there is none."""
        found = await handle.evaluate_handle(_UPLOAD_TRIGGERS_JS)
        try:
            props = await found.get_properties()
            triggers = [e for p in props.values() if (e := p.as_element()) is not None]
        finally:
            await found.dispose()
        for trigger in triggers:
            chooser: FileChooser | None = None
            try:
                async with self._page.expect_file_chooser(timeout=_TRIGGER_CHOOSER_MS) as info:
                    await self._safe_click(trigger, review)
                chooser = await info.value
            except PlaywrightTimeoutError:
                break  # clicked, but no picker: the input itself takes the file
            except (PlaywrightError, _Refused):
                continue  # not clickable, or the gate refused it (a Submit): the next one
            if await chooser.element.evaluate("(e, t) => e === t", handle):
                await chooser.set_files(path, timeout=self._settings.action_timeout_ms)
                return
            break  # a picker for another field: leave it unanswered
        await handle.set_input_files(path, timeout=self._settings.action_timeout_ms)

    async def _click(self, handle: ElementHandle, facts: ElementFacts, review: bool) -> None:
        if facts.tag == "input" and facts.type in {"radio", "checkbox"}:
            await self._click_box(handle, review)
            return
        await self._safe_click(handle, review)

    async def _click_box(
        self, handle: ElementHandle, review: bool, want: bool | None = None
    ) -> None:
        """Click a radio or checkbox input the way a person does (:data:`BOX_TARGETS_JS`):
        the input when it is the element at its own centre, else the styled box drawn for
        it, else its label, never on a link. Seen live (HuntingCube): the input takes no
        pointer events, the click on it timed out, and the fallback click on its label's
        centre opened the "Terms & Conditions" link there and lost the filled form. With
        ``want``, the next candidate is clicked until the input shows that state."""
        found = await handle.evaluate_handle(BOX_TARGETS_JS)
        try:
            props = await found.get_properties()
            targets = [e for p in props.values() if (e := p.as_element()) is not None]
        finally:
            await found.dispose()
        failure = "element is not visible"
        for target in targets:
            try:
                await self._safe_click(target, review, links=False)
            except PlaywrightError as exc:
                failure = exc.message
                continue
            if want is None or await self._shows_checked(handle, want):
                return
            failure = "the box did not change"
        raise PlaywrightError(failure)

    @staticmethod
    async def _is_checked(handle: ElementHandle) -> bool:
        state: object = await handle.evaluate(
            "e => e.checked === undefined ? e.getAttribute('aria-checked') === 'true' : e.checked"
        )
        return bool(state)

    async def _shows_checked(self, handle: ElementHandle, want: bool) -> bool:
        for _ in range(_BOX_POLLS):
            if await self._is_checked(handle) == want:
                return True
            await asyncio.sleep(_BOX_POLL_S)
        return False

    async def _safe_click(
        self, handle: ElementHandle, review: bool, *, traced: bool = False, links: bool = True
    ) -> None:
        """Click where the gate looked: the centre of the element's visible box.

        The element at that point (``elementFromPoint`` in the element's own frame) and
        every control inside the element are classified first, so a click on a wrapper,
        a label or a small form can never land on a Submit control (ADR-0005).
        ``traced``: the value this click enters was already traced as a whole (a date
        picker's day cell for a traced date), so the click is not a choice of its own.
        ``links=False``: a click meant to tick a box fails instead of landing on a link
        (a "Terms & Conditions" link inside the box's label)."""
        point = click_point_from_js(await handle.evaluate(CLICK_POINT_JS))
        if not links and point.hit is not None and point.hit.href is not None:
            msg = f"the click would open the link {point.hit.name[:80]!r}"
            raise PlaywrightError(msg)
        checked = [point.hit] if point.hit is not None else []
        for facts in [*checked, *point.inner]:
            if self._classify(facts, review).submit_like:
                where = "lands on" if facts is point.hit else "would also reach"
                raise _Refused(
                    GateRefusalCode.SUBMIT_LIKE_CONTROL,
                    f"this click {where} {facts.name[:80]!r}, a Submit control; "
                    "only submit_application may press it",
                )
        hit = point.hit
        known = self._known
        if (
            not traced
            and known is not None
            and hit is not None
            and not self._choice_traced(known, hit)
        ):
            # A click on a wrapper or label that lands on a radio or checkbox picks it.
            self._refuse_untraced(hit.name)
        href = (hit.href or "") if hit is not None else ""
        if href.lower().startswith(("http://", "https://")) and not self._pin.allows_url(href):
            self._note_refused_link(href)
            raise _Refused(
                GateRefusalCode.OFF_DOMAIN_NAVIGATION, f"link to {host_of(href)} is not pinned"
            )
        if point.position is None:
            msg = "element is not visible"
            raise PlaywrightError(msg)
        x, y = point.position
        position: Position = {"x": x, "y": y}
        await handle.click(position=position, timeout=self._settings.action_timeout_ms)

    async def _select(self, handle: ElementHandle, value: str) -> None:
        limit = self._settings.action_timeout_ms
        try:
            await handle.select_option(label=value, timeout=limit)
        except PlaywrightError:
            await handle.select_option(value=value, timeout=limit)

    async def _type(self, handle: ElementHandle, value: str, review: bool) -> str | None:
        """Type ``value``; a date into a date field goes through :meth:`_fill_date`."""
        readings = date_readings(value)
        if readings:
            raw: object = await handle.evaluate(_DATE_FIELD_JS)
            info = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
            if info.get("native") or info.get("dateish"):
                return await self._fill_date(handle, value, readings, info, review)
        await handle.fill(value, timeout=self._settings.action_timeout_ms)
        return None

    def _date_meant(self, readings: set[date], value: str, fmt: DateFormat | None) -> date | None:
        """The one date ``value`` means: its only reading, else the reading that is a
        date the run was given, else its reading in the field's own format."""
        if len(readings) == 1:
            return next(iter(readings))
        given: set[date] = readings & self._known.dates() if self._known is not None else set()
        if len(given) == 1:
            return next(iter(given))
        return fmt.read(value) if fmt is not None else None

    async def _fill_date(
        self,
        handle: ElementHandle,
        value: str,
        readings: set[date],
        info: dict[str, object],
        review: bool,
    ) -> str | None:
        """Set a date field to the date ``value`` names, the way a person would: a native
        date input takes ``YYYY-MM-DD``; a text field the date in its placeholder's
        format, filled and then typed key by key (masked inputs take only keys); a
        field that still shows something else (a picker that ignores typing, a
        read-only one) through its calendar: month and year selects, then the day.
        Seen live: a picker took typed text but kept no date, and its month and year
        selects were refused as untraced (the date as a whole is what was traced).
        The field must show the date at the end, else the act reports a problem."""
        limit = self._settings.action_timeout_ms
        fmt = field_format(str(info.get("placeholder") or "")) or field_format(
            str(info.get("label") or "")
        )
        target = self._date_meant(readings, value, fmt)
        if target is None:
            return f"type failed: {value!r} reads as more than one date here; type it as YYYY-MM-DD"
        if info.get("native"):
            await handle.fill(target.isoformat(), timeout=limit)
            return (
                None
                if await self._date_shown(handle, target, None)
                else ("type failed: the date field did not take the date")
            )
        if not info.get("readonly"):
            text = fmt.format(target) if fmt is not None else value
            for keys in (False, True):
                try:
                    if keys:
                        await handle.fill("", timeout=limit)
                        await handle.type(text, timeout=limit)
                    else:
                        await handle.fill(text, timeout=limit)
                    await handle.evaluate("e => e.blur()")
                except PlaywrightError:
                    continue
                await self._settle()
                if await self._date_shown(handle, target, fmt):
                    return None
        problem = await self._pick_date(handle, target, review)
        if problem is None and not await self._date_shown(handle, target, fmt):
            problem = "the field does not show the date after the calendar click"
        return None if problem is None else f"type failed: {problem}"

    async def _date_shown(
        self, handle: ElementHandle, target: date, fmt: DateFormat | None
    ) -> bool:
        try:
            shown = await handle.input_value(timeout=self._settings.action_timeout_ms)
        except PlaywrightError:
            return False
        if fmt is not None:
            return fmt.read(shown) == target
        return target in date_readings(shown)

    async def _calendar(self, handle: ElementHandle) -> dict[str, ElementHandle | None]:
        """The open calendar of ``handle``: ``root``, ``monthSelect`` and ``yearSelect``
        (read afresh each time: a choice may redraw the calendar)."""
        found = await handle.evaluate_handle(_CALENDAR_JS)
        try:
            props = await found.get_properties()
            return {k: p.as_element() for k, p in props.items()}
        finally:
            await found.dispose()

    async def _pick_date(self, handle: ElementHandle, target: date, review: bool) -> str | None:
        """Open the field's calendar and click ``target`` in it (see :meth:`_fill_date`).
        Every click goes through the gate's own click (never Submit). None when done."""
        limit = self._settings.action_timeout_ms
        await self._safe_click(handle, review)
        await self._settle()
        parts = await self._calendar(handle)
        if parts.get("root") is None:
            return "no calendar opened for the date field"
        selects = 0
        year_select = parts.get("yearSelect")
        if year_select is not None:
            years = _strings(await year_select.evaluate("s => [...s.options].map(o => o.text)"))
            if str(target.year) not in (y.strip() for y in years):
                return f"the calendar does not offer the year {target.year}"
            await year_select.select_option(label=str(target.year), timeout=limit)
            await self._settle()
            parts = await self._calendar(handle)
            selects += 1
        month_select = parts.get("monthSelect")
        if month_select is not None:
            names = _strings(await month_select.evaluate("s => [...s.options].map(o => o.text)"))
            wanted = MONTH_NAMES[target.month - 1][:3]
            index = [i for i, n in enumerate(names) if n.strip().casefold().startswith(wanted)]
            if len(index) != 1:
                return "the calendar's month list is not readable"
            await month_select.select_option(index=index[0], timeout=limit)
            await self._settle()
            parts = await self._calendar(handle)
            selects += 1
        root = parts.get("root")
        if root is None:
            return "the calendar closed before the day was chosen"
        args = {
            "year": target.year,
            "day": target.day,
            "name": MONTH_NAMES[target.month - 1],
            "monthShown": selects == 2,
        }
        cell = (await root.evaluate_handle(_DAY_CELL_JS, args)).as_element()
        if cell is None:
            return f"no single day {target.day} to click in the calendar"
        await self._safe_click(cell, review, traced=True)
        await self._settle()
        return None

    async def _choose(
        self, handle: ElementHandle, facts: ElementFacts, value: str, review: bool
    ) -> str | None:
        """``select`` on a custom dropdown (an ARIA combobox or a button that opens a
        listbox): open it, type ``value`` to filter when it takes text, click the one
        option that names ``value`` and check the dropdown now shows it. Every click goes
        through the gate's own click (never Submit; the option must be traced, QA1); no
        key is ever pressed. Returns a problem for the run, or None."""
        if not value.strip():
            return "select failed: no value"
        window = self._write_window
        self._write_window = None  # opening the list may send nothing (H4, H6)
        try:
            await self._safe_click(handle, review)
        finally:
            self._write_window = window
        if facts.editable:
            await handle.fill(value, timeout=self._settings.action_timeout_ms)
        option, name = await self._find_option(value)
        if option is None:
            return f"select failed: {name}"
        await self._safe_click(option, review)
        await self._settle()
        try:
            shown: object = await handle.evaluate(_SHOWN_VALUE_JS)
        except PlaywrightError:
            shown = ""
        if _option_key(name) not in _option_key(str(shown)):
            return f"select failed: the dropdown does not show {name[:80]!r} after the click"
        return None

    async def _find_option(self, value: str) -> tuple[ElementHandle | None, str]:
        """The one visible option naming ``value`` (an exact name first, then the one
        name starting with it, then the one containing it), waiting briefly for the
        list to render. ``(None, why)`` when there is none or several at the first
        tier that has any: never the closest guess (QA1). Seen live: "Graduate" is
        "Graduate/University", not "Post Graduate"."""
        wanted = _option_key(value)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.action_timeout_ms / 1000
        while True:
            named: list[tuple[ElementHandle, str]] = []
            for option in await self._page.query_selector_all("[role=option]"):
                try:
                    if not await option.is_visible():
                        continue
                    label = await option.get_attribute("aria-label") or await option.inner_text()
                except PlaywrightError:
                    continue
                named.append((option, " ".join(label.split())))
            # Whole words only. Seen live: "0 days" matched "15 - 30 Days", "30 - 60 Days"
            # and two more by their characters, and the select failed as ambiguous.
            exact = [(h, n) for h, n in named if _option_key(n) == wanted]
            leading = [
                (h, n) for h, n in named if wanted and f"{_option_key(n)} ".startswith(f"{wanted} ")
            ]
            partial = [
                (h, n) for h, n in named if wanted and f" {wanted} " in f" {_option_key(n)} "
            ]
            for found in (exact, leading, partial):
                if len(found) == 1:
                    return found[0]
                if len(found) > 1:
                    return None, f"{len(found)} options match {value[:80]!r}; observe and click one"
            if loop.time() >= deadline:
                return None, f"no option {value[:80]!r} in the list"
            await asyncio.sleep(0.2)

    async def _set_checked(
        self, handle: ElementHandle, facts: ElementFacts, checked: bool, review: bool
    ) -> None:
        if await self._is_checked(handle) == checked:
            return
        if facts.tag == "input" and facts.type in {"radio", "checkbox"}:
            await self._click_box(handle, review, want=checked)
            return
        await self._click(handle, facts, review)

    async def _backstop(self, state: PageState) -> bool:
        """BF2 backstop: a confirmation (URL or text, in any pinned frame) that this
        session had not seen before, with no gated submit, means some action submitted
        the form. Record it once."""
        documents = self._trusted(state.documents)
        if self._status is not None:
            self._confirmations.absorb(documents)
            return False
        conf = self._confirmations.check(documents)
        if conf is None:
            return False
        if self._held is not None:
            # The gated press is still open: this confirmation is its outcome, which
            # settle_submit records; it is not a second, unplanned submit.
            self._held.confirmation = self._held.confirmation or conf
            return False
        await self._record_unplanned(conf, state)
        return True

    async def _record_unplanned(self, conf: Confirmation, state: PageState) -> None:
        """BF2 backstop: mark ``submitted_unplanned`` and consume the key (ADR-0005).

        Unconditional: the lifecycle event is recorded even when evidence capture or the
        key consumption fails, so a resumed run can never fill and submit again (R1)."""
        self._status = ApplyStatus.SUBMITTED_UNPLANNED
        _log.warning("BF2 backstop: unplanned submit detected on %s", host_of(state.url))
        consumed = False
        try:
            await self._safe_evidence(EvidenceKind.CONFIRMATION, "unplanned-confirmation")
            await self._safe_evidence(EvidenceKind.SCREENSHOT, "unplanned-confirmation")
            consumed = await self._consume_key("BF2 backstop: unplanned submit")
        finally:
            self._trace(
                "backstop", url=state.url, detail=f"key consumed={consumed}; {conf.summary}"
            )
            if self._deps.events is not None:
                await self._deps.events.submitted(
                    self._job, unplanned=True, confirmation=conf.summary
                )

    def _submit_request(self, *, charges: bool, reason: str, autonomy: bool) -> SideEffectRequest:
        # The raw company name: the policy normalises it and falls back to the lower-cased
        # name when normalising leaves nothing (non-Latin names, "-"), A8.
        charge_list = (
            [
                BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY),
                BudgetCharge(
                    kind=BudgetKind.ACTIVE_APPLICATIONS_PER_COMPANY,
                    subject=self._job.posting.company.strip() or None,
                ),
            ]
            if charges
            else []
        )
        if charges and is_naukri_host(host_of(self._page.url)):
            # In the same authorisation as the key (R1): refused at the cap, refunded
            # with it when nothing went out.
            charge_list.append(BudgetCharge(kind=BudgetKind.NAUKRI_APPLICATIONS_PER_DAY))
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
        """Consume the submit key for a submit that already happened (BF2, R1).

        ``PolicyService.record_performed`` is never refused by the kill switch, a
        pause, autonomy or a cap, so an unplanned submit always uses the key; False
        means the key was already used (or the store is unreachable: the
        ``submitted_unplanned`` lifecycle state then remains the record).
        """
        try:
            request = self._submit_request(charges=True, reason=reason, autonomy=False)
            await self._deps.policy.record_performed(request)
        except SnoozeHireError as exc:
            _log.warning("could not consume the submit key: %s", exc.code)
            return False
        except Exception as exc:  # e.g. "database is locked": the lifecycle still records it
            _log.warning("could not consume the submit key: %s", type(exc).__name__)
            return False
        return True  # used now, or already used before: either way no resubmit (R1)

    async def _safe_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef | None:
        try:
            return await self._save_evidence(kind, label)
        except (PlaywrightError, OSError) as exc:
            _log.warning("evidence capture failed (%s): %s", kind.value, type(exc).__name__)
            return None

    # ------------------------------------------------------------------ evidence

    async def _screenshot(self) -> bytes:
        """The whole page, else the visible part; always with the secret fields masked
        (BF3), never without. Found live: the full-page capture failed on a long
        application form, so the evidence was missing and every submit there was refused.
        """
        masks = self._mask_locators()
        try:
            return await self._page.screenshot(
                full_page=True, mask=masks, type="png", timeout=_SCREENSHOT_TIMEOUT_MS
            )
        except PlaywrightError as exc:
            _log.info(
                "full-page screenshot failed (%s); capturing the visible page", type(exc).__name__
            )
        return await self._page.screenshot(
            full_page=False, mask=masks, type="png", timeout=_SCREENSHOT_TIMEOUT_MS
        )

    async def save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        """Capture evidence with secrets masked (BF3)."""
        async with self._lock:
            return await self._save_evidence(kind, label)

    async def _save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        store = self._deps.evidence
        secrets = tuple(self._secret_values)
        state = await self._state()
        if kind is EvidenceKind.SCREENSHOT:
            ref = store.write_screenshot(await self._screenshot(), label)
        elif kind is EvidenceKind.PAGE_HTML:
            ref = store.write_page(await self._page.content(), label, secrets)
        elif kind is EvidenceKind.STEP_TRACE:
            ref = store.write_trace(self.trace, label, secrets)
        else:
            found = [
                (url, conf)
                for url, text in self._trusted(state.documents)
                if (conf := detect_confirmation(url, text, portal=self._job.portal)) is not None
            ]
            url, conf = found[0] if found else (state.url, None)
            ref = store.write_confirmation(
                url=url, text=conf.text if conf else None, label=label, secrets=secrets
            )
        self._evidence_fp[kind] = state.fingerprint
        return ref

    # ------------------------------------------------------------------ submit

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        """Press Submit after every check (ADR-0005, R1, A6, A7, BF2, BF3, H4)."""
        return await self._submit(request, hold=False)

    async def begin_submit(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        """Press Submit with every check of :meth:`submit_application`, for a site that
        asks its questions only after the press (seen live: Naukri's Apply sends the
        application, then a question drawer opens). A confirmation within a few seconds
        settles it at once (``submitted``); otherwise the outcome is held, nothing is
        recorded yet, and :meth:`settle_submit` must follow once the questions are done.
        Held, the result's ``status`` is ``unknown`` with a ``held:`` detail."""
        return await self._submit(request, hold=True)

    async def settle_submit(self, *, press: str | None = None) -> SubmitApplicationOutput:
        """Record the held Submit once: ``submitted`` when a confirmation shows, else
        ``unknown`` (BF2, R1). Refused when nothing is held.

        ``press``: the site's Submit control, pressed once more as part of this same held
        Submit, on the job's pinned page only. Seen live (Greenhouse): the first press
        only mails the member a security code; once it is entered, Submit is pressed
        again and that press sends the application. One authorisation, one record."""
        async with self._lock:
            held = self._held
            if held is None:
                return self._submit_refused(
                    GateRefusalCode.UNKNOWN_TARGET.value, "no Submit is waiting to be settled"
                )
            # Still held while waiting: the site's last request after its questions (the
            # answers, then the confirmation page) belongs to this press.
            try:
                if held.confirmation is not None:
                    conf, detail = held.confirmation, held.detail
                else:
                    detail = held.detail
                    if press is not None:
                        # Open while the second press's request goes out, as for the first.
                        self._gate_open = True
                        try:
                            detail = await self._press_again(press, detail)
                            conf, detail = await self._await_confirmation(detail)
                        finally:
                            self._gate_open = False
                    else:
                        conf, detail = await self._await_confirmation(detail)
            except BaseException:
                self._held = None
                await self._unknown_after_error(held.auth)
                raise
            self._held = None
            return await self._finish_submit(
                conf, detail, held.auth, held.target, held.facts, held.evidence
            )

    async def _press_again(self, target: str, detail: str) -> str:
        """Press the held Submit's control once more (:meth:`settle_submit`); returns the
        detail to keep. Only a control on the job's pinned page, posting to it, is
        pressed; anything else is noted and left alone (the outcome stays ``unknown``)."""
        resolved = await self._resolve(target)
        if resolved is None:
            return f"{detail}; the second Submit was not found".strip("; ")
        handle, _frame = resolved
        facts = await self._facts(handle)
        refusal = self._submit_pin_refusal(
            [u for u in (self._page.url, facts.frame_url, facts.form_action) if u]
        )
        if refusal is not None:
            return f"{detail}; the second Submit was not pressed: {refusal}".strip("; ")
        try:
            await handle.click(timeout=self._settings.action_timeout_ms)
        except PlaywrightError as exc:
            return f"{detail}; the second Submit raised: {exc.message[:120]}".strip("; ")
        self._trace("submit_application", target=target, facts=facts, outcome="pressed_again")
        return detail

    async def _submit(
        self, request: SubmitApplicationInput, *, hold: bool
    ) -> SubmitApplicationOutput:
        async with self._lock:
            try:
                await self._guard()
            except SnoozeHireError as exc:
                return self._submit_refused(policy_refusal_code(exc), exc.message)
            if self._status is not None:
                return self._submit_refused(
                    GateRefusalCode.ALREADY_SUBMITTED.value, f"already {self._status.value}"
                )
            if self._held is not None:
                return self._submit_refused(
                    GateRefusalCode.ALREADY_SUBMITTED.value, "a pressed Submit is not settled yet"
                )
            events = self._deps.events
            if events is not None and await events.already_submitted(self._job):
                return self._submit_refused(
                    GateRefusalCode.ALREADY_SUBMITTED.value, "the tracker shows it went out (A7)"
                )
            refusal = self._submit_pin_refusal([self._page.url])
            if refusal is not None:
                return self._submit_refused(GateRefusalCode.OFF_DOMAIN_NAVIGATION.value, refusal)
            resolved = await self._resolve(request.target)
            if resolved is None:
                return self._submit_refused(GateRefusalCode.UNKNOWN_TARGET.value, "no such element")
            handle, _frame = resolved
            # The control's frame and the place its form posts to must be the job's too: a
            # form on the right page can still post to another host or tenant (S3).
            target = await self._facts(handle)
            refusal = self._submit_pin_refusal(
                [u for u in (target.frame_url, target.form_action) if u]
            )
            if refusal is not None:
                return self._submit_refused(GateRefusalCode.OFF_DOMAIN_NAVIGATION.value, refusal)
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
                # Seen live: with auto-capture on, "save a screenshot first" sent the model
                # looking for a tool it does not have; the capture is the engine's own.
                detail = (
                    "the engine could not capture this page for evidence; nothing was "
                    "submitted (retry later, or apply by hand)"
                    if self._settings.auto_capture_pre_submit_evidence
                    else "save a screenshot and the page first"
                )
                return self._submit_refused(GateRefusalCode.EVIDENCE_MISSING.value, detail)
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
                    GateRefusalCode.FORM_INCOMPLETE.value,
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
                naukri = self._deps.naukri
                if naukri is not None and is_naukri_host(host_of(self._page.url)):
                    await naukri.before_apply()  # Apply clicks are paced (S1)
                await self._charge_linkedin(self._page.url, "submit")
                auth = await self._deps.policy.authorize(
                    self._submit_request(charges=True, reason="gated submit", autonomy=True)
                )
            except SnoozeHireError as exc:
                return self._submit_refused(policy_refusal_code(exc), exc.message, evidence)
            try:
                facts = await self._facts(handle)
            except BaseException:
                # Nothing was pressed yet: release the key and refund the caps (R1).
                await self._settle_grant(auth, SideEffectOutcome.NOT_PERFORMED)
                raise
            return await self._press_submit(
                handle, request.target, facts, auth, evidence, hold=hold
            )

    def _submit_pin_refusal(self, urls: list[str]) -> str | None:
        """Why Submit may not be pressed for a page, frame or form at ``urls`` (or None)."""
        for url in urls:
            try:
                self._pin.check_typing(url)
            except DomainNotAllowed as exc:
                return exc.message
            if not self._tenant_ok(url):
                return f"{host_of(url)} shows another company's portal, not this job's"
        return None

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
        *,
        hold: bool = False,
    ) -> SubmitApplicationOutput:
        self._submit_responses = []
        errors_before = await self._field_errors()
        self._press_writes = 0
        self._gate_open = True
        conf: Confirmation | None = None
        detail = ""
        try:
            try:
                try:
                    await handle.click(timeout=self._settings.action_timeout_ms)
                except PlaywrightError as exc:
                    detail = f"click raised after authorisation: {exc.message[:120]}"
                wait_ms = min(self._settings.confirmation_wait_ms, _HOLD_WAIT_MS) if hold else None
                conf, detail = await self._await_confirmation(detail, wait_ms=wait_ms)
            finally:
                self._gate_open = False
        except BaseException:
            # Any other error or a cancellation after the click may have been pressed:
            # never leave the key "reserved" with nobody to finish it (BF2, R1, H3).
            await self._unknown_after_error(auth)
            raise
        if conf is None and hold:
            # The site asks its questions now; the outcome is recorded by settle_submit
            # (or as unknown when the session closes first). The grant stays open.
            self._held = _HeldSubmit(auth, target, facts, evidence, detail)
            self._trace("submit_application", target=target, facts=facts, outcome="held")
            return SubmitApplicationOutput(
                status=SubmitStatus.UNKNOWN,
                detail=f"{HELD_PREFIX} pressed; answer the site's questions, then settle it",
                evidence=evidence,
            )
        if conf is None:
            kept = await self._form_kept(handle, errors_before)
            if kept and await self._settle_grant(auth, SideEffectOutcome.NOT_PERFORMED):
                return await self._form_rejected(target, facts, evidence, kept)
        return await self._finish_submit(conf, detail, auth, target, facts, evidence)

    async def _field_errors(self) -> list[str]:
        """The field errors the page shows now (:data:`_FIELD_ERRORS_JS`); [] on failure."""
        try:
            found: object = await self._page.evaluate(_FIELD_ERRORS_JS)
        except PlaywrightError:
            return []
        return [str(t) for t in cast("list[object]", found)] if isinstance(found, list) else []

    async def _form_kept(self, handle: ElementHandle, before: list[str]) -> list[str]:
        """The new field errors when the pressed form is still there, showing errors it
        did not show before, and **no request that could carry data** (POST, PUT...)
        left the browser during the press: the site's own validation stopped it and
        nothing was sent. [] otherwise (any write, or no new error: the outcome stays
        unknown, BF2). Seen live (Ceipal): required custom fields left empty showed
        "This field is required" and the job was recorded as maybe sent."""
        if self._press_writes:
            return []
        try:
            if not await handle.is_visible():
                return []
        except PlaywrightError:
            return []
        remaining = list(before)
        new: list[str] = []
        for text in await self._field_errors():
            if text in remaining:
                remaining.remove(text)
            else:
                new.append(text)
        return new

    async def _form_rejected(
        self, target: str, facts: ElementFacts, evidence: list[EvidenceRef], errors: list[str]
    ) -> SubmitApplicationOutput:
        """The form stayed open with field errors and nothing was sent: the key is
        released and the caps refunded already (R1), so the run can fix the fields and
        submit again."""
        shown = "; ".join(dict.fromkeys(errors))[:400]
        detail = (
            f"the site kept the form open and showed: {shown}. Nothing was sent; fix those "
            "fields (look for the ones marked as errors), then submit again"
        )
        self._trace(
            "submit_application", target=target, facts=facts, outcome="form_rejected", detail=detail
        )
        ref = await self._safe_evidence(EvidenceKind.SCREENSHOT, "submit-rejected")
        if ref is not None:
            evidence.append(ref)
        return SubmitApplicationOutput(
            status=SubmitStatus.REFUSED,
            refusal=GateRefusalCode.FORM_INCOMPLETE.value,
            detail=self._scrub(detail),
            evidence=evidence,
        )

    async def _finish_submit(
        self,
        conf: Confirmation | None,
        detail: str,
        auth: Authorization,
        target: str,
        facts: ElementFacts,
        evidence: list[EvidenceRef],
    ) -> SubmitApplicationOutput:
        """Record a pressed Submit once: ``submitted`` with a confirmation, else ``unknown``."""
        policy = self._deps.policy
        events = self._deps.events
        if conf is not None:
            try:
                await policy.complete(auth, SideEffectOutcome.DONE)
            except BaseException:
                await self._unknown_after_error(auth)
                raise
            self._status = ApplyStatus.SUBMITTED
            await self._confirm_account()  # an application through it went out (B3)
            self._trace("submit_application", target=target, facts=facts, detail=conf.summary)
            for kind in (EvidenceKind.CONFIRMATION, EvidenceKind.SCREENSHOT):
                ref = await self._safe_evidence(kind, "confirmation")
                if ref is not None:
                    evidence.append(ref)
            if events is not None:
                await events.submitted(self._job, unplanned=False, confirmation=conf.summary)
            return SubmitApplicationOutput(
                status=SubmitStatus.SUBMITTED,
                detail=self._scrub(conf.text or "confirmation URL detected"),
                confirmation_url=self._scrub(conf.url or self._page.url),
                evidence=evidence,
            )
        refusal = self._site_refusal()
        if refusal is not None and await self._settle_grant(auth, SideEffectOutcome.NOT_PERFORMED):
            return await self._refused_by_site(target, facts, evidence, *refusal)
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
            detail=self._scrub(
                detail or "no confirmation appeared; re-check before any retry (BF2)"
            ),
            evidence=evidence,
        )

    async def _refused_by_site(
        self,
        target: str,
        facts: ElementFacts,
        evidence: list[EvidenceRef],
        status: int,
        meaning: str,
    ) -> SubmitApplicationOutput:
        """The site's own apply request answered a refusal (:data:`_SITE_REFUSALS`):
        nothing went out, the key is released and the caps refunded already (R1). A
        CAPTCHA or rate limit parks the job (BF5); a refusal waits for tomorrow's cap."""
        detail = f"HTTP {status}: {meaning}; nothing was sent"
        self._trace(
            "submit_application", target=target, facts=facts, outcome="site_refused", detail=detail
        )
        ref = await self._safe_evidence(EvidenceKind.SCREENSHOT, "submit-refused")
        if ref is not None:
            evidence.append(ref)
        if status == 406:
            raise Blocked(ParkReason.CAPTCHA, detail, action="apply by hand, or retry later")
        if status == 429:
            raise Blocked(ParkReason.BOT_WALL, detail, action="retry later")
        return SubmitApplicationOutput(
            status=SubmitStatus.REFUSED,
            refusal=PolicyRefusal.CAP_REACHED.value,
            detail=detail,
            evidence=evidence,
        )

    async def _settle_grant(self, auth: Authorization, outcome: SideEffectOutcome) -> bool:
        """Complete ``auth`` even while this task is being cancelled; False on failure."""
        try:
            await asyncio.shield(self._deps.policy.complete(auth, outcome))
        except Exception:
            _log.exception("could not complete the submit grant as %s", outcome.value)
            return False
        return True

    async def _unknown_after_error(self, auth: Authorization) -> None:
        """BF2: Submit may have been pressed and the outcome is unknown. Record it as
        ``uncertain`` (the key stays used) and mark the job ``unknown`` for a re-check."""
        self._status = ApplyStatus.UNKNOWN
        await self._settle_grant(auth, SideEffectOutcome.UNCERTAIN)
        events = self._deps.events
        if events is None:
            return
        try:
            await asyncio.shield(
                events.unknown(self._job, detail="the engine failed while pressing Submit")
            )
        except Exception:
            _log.exception("could not record the unknown submit")

    async def _await_confirmation(
        self, detail: str, *, wait_ms: int | None = None
    ) -> tuple[Confirmation | None, str]:
        loop = asyncio.get_running_loop()
        limit = self._settings.confirmation_wait_ms if wait_ms is None else wait_ms
        deadline = loop.time() + limit / 1000
        nav_before = len(self._blocked_navigations)
        while True:
            await self._settle()
            await self._adopt_popups()
            try:
                state = await self._state()
            except PlaywrightError:
                state = None
            if state is not None:
                # Only a confirmation that was not on screen before the press counts: a
                # "Thanks for applying!" footer on the form page is not one (BF2, R1).
                # Only pinned pages count: never a page a redirect took us to (S3).
                conf = self._confirmations.check(self._trusted(state.documents))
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
            status=SubmitStatus.REFUSED,
            refusal=code,
            detail=self._scrub(detail)[:500],
            evidence=evidence or [],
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
            lookup = self._account_host(host)
            accounts = self._deps.accounts
            account: PortalAccount | None = None
            if lookup != host and isinstance(accounts, FindsAccounts):
                # An account already kept for the page's own host (stored before sign-ins
                # were kept per employer, or added by the member) is used as it is,
                # never replaced by a second one under the employer's domain.
                account = await accounts.find(self.member_id, host)
                if account is not None:
                    lookup = account.host
            stand_in = False
            if account is None and accounts is not None:
                if request.field is CredentialField.PASSWORD or not isinstance(
                    accounts, FindsAccounts
                ):
                    account = await accounts.account_for(self.member_id, lookup)
                else:
                    # B3: an e-mail or user-name field alone never makes an account (a
                    # guest form asks for the e-mail too); only a password field does.
                    account = await accounts.find(self.member_id, lookup)
                    if account is None and request.field is CredentialField.EMAIL:
                        account = await self._sign_up_stand_in(accounts, lookup)
                        stand_in = account is not None
            if account is None or not host_matches(lookup, account.host):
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
            self._write_window = _FIELDS_WINDOW
            try:
                await handle.fill(value, timeout=self._settings.action_timeout_ms)
            except PlaywrightError:
                await self._deps.policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
                return ToolOk(ok=False, detail="could not type into the field")
            finally:
                self._write_window = None
            await self._deps.policy.complete(auth, SideEffectOutcome.DONE)
            self._trace(
                "fill_credential", target=request.target, facts=facts, value_hint="[secret]"
            )
            if stand_in:
                return ToolOk(
                    ok=True,
                    detail=(
                        "email typed (no account is kept for this site: if it asks for a "
                        "password, fill_credential makes one)"
                    ),
                )
            self._account_in_use = account
            if account.confirmed:
                return ToolOk(ok=True, detail=f"{request.field.value} typed (an existing account)")
            return ToolOk(
                ok=True,
                detail=(
                    f"{request.field.value} typed (a new account the site has not confirmed "
                    "yet: use its create-account form with these details; sign in only if "
                    "the site says the account already exists)"
                ),
            )

    async def _sign_up_stand_in(self, accounts: object, host: str) -> PortalAccount | None:
        """An unsaved stand-in that carries only the address a new account would sign up
        with, so an e-mail field is filled without making an account (B3); None when
        the lookup cannot say which address that is."""
        if not isinstance(accounts, KnowsSignUpEmail):
            return None
        email = await accounts.sign_up_email(self.member_id)
        if not email:
            return None
        return PortalAccount(
            member_id=self.member_id,
            host=host,
            email=email,
            password_ref=SecretRef(member_id=self.member_id, name=f"portal/{host}/password"),
            created_by_engine=True,
            confirmed=False,
        )

    async def _confirm_account(self) -> None:
        """B3: the site confirmed the engine-made account this run typed (a code it sent
        to the member's mailbox was entered, or an application through it went out)."""
        account = self._account_in_use
        accounts = self._deps.accounts
        if account is None or account.confirmed or not isinstance(accounts, ConfirmsAccounts):
            return
        try:
            await accounts.confirm(self.member_id, account.host)
        except Exception:  # the run goes on; the next run is told to create it again
            _log.warning("could not mark the account on %s confirmed", account.host)
            return
        self._account_in_use = account.model_copy(update={"confirmed": True})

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
            domains = list(self._deps.otp_sender_domains)
        else:
            domains = sorted(
                {p for p in self._pin.pins if "." in p and not p.replace(".", "").isdigit()}
            )
        # Seen live (Stryker): the employer's careers site handed off to its Workday
        # tenant, which mails the verification link from myworkday.com with a link on
        # the tenant's host; scoped by the apply host alone, neither was found. The
        # page's own pinned tenant adds its platform's senders and its exact host.
        url = self._page.url
        tenant = tenant_of(url, self._tenant_hosts)
        if tenant is not None and self._pin.allows_url(url) and self._tenant_ok(url):
            with contextlib.suppress(ValueError):
                domains += otp_sender_domains(PortalKind(tenant.family), host_of(url))
        return list(dict.fromkeys(domains)) or ["localhost"]

    def _otp_sender_names(self) -> list[str]:
        """The employer's compact name, when the apply page is a tenant on a job
        platform: such platforms (Oracle Recruiting Cloud, seen live) mail the code from
        the employer's own domain, which the apply host does not name."""
        if not on_job_platform(host_of(self._job.apply_url)):
            return []
        name = otp_sender_name(self._job.posting.company)
        return [name] if name else []

    async def fill_otp(self, request: FillOtpInput) -> FillOtpOutput:
        """Fetch a one-time code (or an emailed link) and enter it; never returned (B4,
        BF4, SEC1). ``request.channel`` says where it comes from: the member's mailbox,
        a text to the member's phone, or the authenticator key kept for the site's
        account. Every check that can refuse runs before a read is charged."""
        async with self._lock:
            await self._guard()
            form = self._form_key(self._page.url)
            used = self._otp_reads.get(form, 0)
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
                shape = _otp_box_refusal(facts)
                if shape is not None:
                    self._trace("fill_otp", outcome="refused", detail=shape)
                    return FillOtpOutput(
                        status=FillOtpStatus.REFUSED, reads_used=used, detail=shape
                    )
            state = await self._state()
            page_text = " ".join(t for _, t in self._trusted(state.documents))
            # B4/SEC1: a code is only fetched for a page that asks for that kind of code,
            # and only from a source the member set up.
            refusal = _channel_refusal(request.channel, page_text)
            if refusal is None:
                refusal = await self._channel_unavailable(request.channel, facts)
            if refusal is not None:
                self._trace("fill_otp", outcome="refused", detail=refusal)
                return FillOtpOutput(status=FillOtpStatus.REFUSED, reads_used=used, detail=refusal)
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
                        reason=(
                            f"read the {request.channel.value} {request.kind.value} for "
                            f"{host_of(self._page.url)}"
                        ),
                    )
                )
            except SnoozeHireError as exc:
                return FillOtpOutput(
                    status=FillOtpStatus.REFUSED, reads_used=used, detail=policy_refusal_code(exc)
                )
            now = self._deps.clock()
            asked = min(self._form_seen_at.get(form, now), now)
            if request.channel is OtpChannel.EMAIL:
                return await self._email_otp(request, auth, form, used, asked, handle, facts)
            try:
                code, detail = await self._phone_code(request.channel, facts, asked)
            except (KillSwitchEngaged, ModulePaused):
                await self._deps.policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
                raise
            await self._deps.policy.complete(auth, SideEffectOutcome.DONE)
            total = min(2, used + 1)
            self._otp_reads[form] = total
            if code is None:
                self._trace("fill_otp", target=request.target or "", outcome="not_found")
                return FillOtpOutput(
                    status=FillOtpStatus.NOT_FOUND, reads_used=total, detail=detail
                )
            return await self._enter_otp(request, handle, facts, code, None, total)

    async def _email_otp(
        self,
        request: FillOtpInput,
        auth: Authorization,
        form: str,
        used: int,
        asked: datetime,
        handle: ElementHandle | None,
        facts: ElementFacts | None,
    ) -> FillOtpOutput:
        """The emailed code or link, from the site's senders in the member's mailbox."""
        mail = self._deps.mail
        if mail is None:  # checked before the read was charged
            await self._deps.policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
            return FillOtpOutput(status=FillOtpStatus.REFUSED, reads_used=used, detail="no mailbox")
        otp_request = OtpRequest(
            member_id=self.member_id,
            opportunity_id=self.opportunity_id,
            sender_domains=self._otp_senders(),
            sender_names=self._otp_sender_names(),
            requested_at=asked - timedelta(seconds=30),
            window_seconds=self._settings.otp_window_seconds,
            max_reads=2 - used,
            kind=request.kind,
            form_id=form[:200],
        )
        try:
            result = await mail.fetch_otp(otp_request)
        except SnoozeHireError as exc:
            await self._deps.policy.complete(auth, SideEffectOutcome.UNCERTAIN)
            return FillOtpOutput(status=FillOtpStatus.NOT_FOUND, reads_used=used, detail=exc.code)
        await self._deps.policy.complete(auth, SideEffectOutcome.DONE)
        total = min(2, used + max(result.reads_used, 1))
        self._otp_reads[form] = total
        if not result.found:
            self._trace("fill_otp", target=request.target or "", outcome="not_found")
            return FillOtpOutput(
                status=FillOtpStatus.NOT_FOUND, reads_used=total, detail="no code yet"
            )
        return await self._enter_otp(request, handle, facts, result.code, result.link, total)

    async def _channel_unavailable(
        self, channel: OtpChannel, facts: ElementFacts | None
    ) -> str | None:
        """Why ``channel`` cannot give this page a code, else None (no read charged)."""
        if channel is OtpChannel.EMAIL:
            return None if self._deps.mail is not None else "no mailbox"
        if channel is OtpChannel.SMS:
            if self._deps.texts is None:
                return "phone codes are not set up (Settings → Phone codes); park (needs_code)"
            if not self._site_words():
                return "this site's texts cannot be told apart from others; park (needs_code)"
            return None
        if await self._authenticator_key(facts) is None:
            return (
                "no authenticator key is kept for this site's account (Settings → Portal "
                "accounts); park (needs_code)"
            )
        return None

    def _site_words(self) -> tuple[str, ...]:
        """The names a text from this site carries (see :func:`site_words`)."""
        apply_host = host_of(self._job.apply_url)
        portal = self._job.portal
        page_host = host_of(self._page.url)
        on_platform = portal not in (PortalKind.UNKNOWN, PortalKind.TESTBED, PortalKind.LINKEDIN)
        if on_platform and page_host:
            on_platform = any(host_matches(page_host, h) for h in KNOWN_ATS_HOSTS.get(portal, ()))
        return site_words(
            company=self._job.posting.company,
            employer_domain=employer_domain(apply_host) if apply_host else None,
            platform=portal.value if on_platform else None,
        )

    async def _authenticator_key(self, facts: ElementFacts | None) -> AuthenticatorKey | None:
        """The authenticator key kept for the account of the page's site (found, never
        created), or None."""
        accounts = self._deps.accounts
        secrets: SecretStore | None = self._deps.secrets
        if secrets is None or not isinstance(accounts, FindsAccounts):
            return None
        host = host_of((facts.frame_url if facts is not None else None) or self._page.url)
        lookup = self._account_host(host)
        account = await accounts.find(self.member_id, lookup)
        if account is None and lookup != host:
            account = await accounts.find(self.member_id, host)
        if account is None:
            return None
        try:
            stored = await secrets.get(portal_authenticator(self.member_id, account.host))
            return load_authenticator(stored.get_secret_value())
        except (SecretUnavailable, ValueError):
            return None

    async def _phone_code(
        self, channel: OtpChannel, facts: ElementFacts | None, asked: datetime
    ) -> tuple[SecretStr | None, str]:
        """The code from the authenticator key or the member's texts, with a detail."""
        if channel is OtpChannel.AUTHENTICATOR:
            key = await self._authenticator_key(facts)
            if key is None:
                return None, "no authenticator key"
            now = self._deps.clock()
            left = seconds_left(key, now)
            if left < _TOTP_FRESH_SECONDS:  # about to expire: type the next one
                await self._deps.sleep(left + 0.5)
                now = max(self._deps.clock(), now + timedelta(seconds=left + 0.5))
            return SecretStr(totp(key, now)), "code entered"
        texts = self._deps.texts
        if texts is None:
            return None, "phone codes are not set up"
        deadline = self._deps.clock() + timedelta(seconds=self._settings.otp_window_seconds)
        result = await texts.fetch(
            TextCodeRequest(requested_at=asked, deadline=deadline, site_words=self._site_words()),
            still_running=self._guard,
        )
        if result.code is None:
            reasons = "; ".join(result.unavailable)
            return None, reasons or "no text with this site's code arrived; park (needs_code)"
        return result.code, "code entered"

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
            # Blanked in screenshots even without a stable selector or one-time-code
            # autocomplete (a placeholder-only box, seen live on TurboHire).
            with contextlib.suppress(PlaywrightError):
                await handle.evaluate("(e, a) => e.setAttribute(a, '')", _SHOT_MASK_ATTR)
            self._write_window = _FIELDS_WINDOW
            try:
                if facts is not None and facts.max_length == 1 and len(value) > 1:
                    # Seen live (Greenhouse): one box per character. Typed key by key from
                    # the first box; the site moves to the next box after each character.
                    await handle.fill("", timeout=self._settings.action_timeout_ms)
                    await handle.focus()
                    await self._page.keyboard.type(value, delay=60)
                else:
                    await handle.fill(value, timeout=self._settings.action_timeout_ms)
            finally:
                self._write_window = None
            self._trace("fill_otp", target=request.target or "", facts=facts, value_hint="[secret]")
            await self._confirm_account()  # the site mailed the member a code (B3)
            return FillOtpOutput(
                status=FillOtpStatus.FILLED, reads_used=total, detail="code entered"
            )
        url = link.get_secret_value() if link is not None else None
        if not url:
            return FillOtpOutput(
                status=FillOtpStatus.NOT_FOUND, reads_used=total, detail="no link in the mail"
            )
        self._add_link_secrets(url)
        # A link on another company's tenant of the same ATS (whose senders it shares,
        # like myworkday.com) is never opened (S3).
        if not self._pin.allows_url(url) or not self._tenant_ok(url):
            self._trace("fill_otp", outcome="refused", detail="verification link is off-domain")
            return FillOtpOutput(
                status=FillOtpStatus.REFUSED, reads_used=total, detail="link is not pinned"
            )
        await self._page.goto(url, wait_until="domcontentloaded")
        self._trace("fill_otp", value_hint="[secret link]", url=host_of(url))
        await self._confirm_account()  # the site mailed the member a link (B3)
        return FillOtpOutput(
            status=FillOtpStatus.LINK_OPENED, reads_used=total, detail="link opened"
        )
