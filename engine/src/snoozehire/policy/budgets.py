"""Budget limits and charge resolution (S1, S6, T4, T7, A8, O7, BF4).

The policy never trusts the caller with the shape of a charge:

* every :class:`BudgetKind` has a limit from the member's config (:func:`limit_for`);
* a side effect always carries its mandatory daily charge (:data:`MANDATORY_CHARGES`),
  even when the caller forgot it ("caps always apply", H6);
* DAY budgets are keyed by the member's **local** date, computed here (S1); a caller
  subject is ignored, so it cannot open a fresh counter;
* SOURCE_DAY budgets are keyed by the local date **and** the normalised source name
  (``jobspy_naukri``, ``ats_greenhouse``), so each non-LinkedIn source has its own daily
  ceiling (S1); the source name is required;
* COMPANY subjects are normalised with :func:`normalize_company`, so "Acme Pvt Ltd"
  and "ACME" share one counter (A8, O7);
* APPLICATION budgets default to the request's opportunity; FORM, RUN and COMPANY
  budgets without a subject are a programming error.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from snoozehire.contracts.config import SnoozeHireConfig, source_budget_key
from snoozehire.contracts.jobs import normalize_company
from snoozehire.contracts.policy import (
    BUDGET_SCOPES,
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    BudgetScope,
    SideEffectKind,
)

__all__ = [
    "AUTONOMY_FOR",
    "MANDATORY_CHARGES",
    "ResolvedCharge",
    "limit_for",
    "local_day",
    "resolve_charges",
]

MANDATORY_CHARGES: dict[SideEffectKind, BudgetKind] = {
    SideEffectKind.SUBMIT_APPLICATION: BudgetKind.APPLICATIONS_PER_DAY,
    SideEffectKind.SEND_EMAIL: BudgetKind.EMAILS_PER_DAY,
    SideEffectKind.CREATE_ACCOUNT: BudgetKind.ACCOUNT_CREATIONS_PER_DAY,
    SideEffectKind.LINKEDIN_ACTION: BudgetKind.LINKEDIN_ACTIONS_PER_DAY,
    SideEffectKind.FETCH_OTP: BudgetKind.OTP_READS_PER_FORM,
}
"""The budget every side effect of a kind is charged against, at least once."""

AUTONOMY_FOR: dict[SideEffectKind, AutonomyAction] = {
    SideEffectKind.SUBMIT_APPLICATION: AutonomyAction.SUBMIT,
    SideEffectKind.SEND_EMAIL: AutonomyAction.OUTREACH_SEND,
    SideEffectKind.CREATE_ACCOUNT: AutonomyAction.ACCOUNT_CREATION,
    SideEffectKind.FETCH_OTP: AutonomyAction.OTP,
}
"""The autonomy switch implied by a side effect when the request names none (H6)."""

_DAILY = frozenset({BudgetScope.DAY, BudgetScope.SOURCE_DAY})
"""Scopes whose counters restart on the member's next local day (S1)."""


def limit_for(
    config: SnoozeHireConfig,
    kind: BudgetKind,
    *,
    known_portal: bool | None = None,
    subject: str | None = None,
) -> float | None:
    """The member's limit for ``kind``; None means unlimited (only the optional T4 run
    budget). T7 turns are 15 on a known portal and 40 on an unknown one; with
    ``known_portal`` None (a plain charge) the larger bound applies. A per-source budget
    (S1) uses the limit of the source named by ``subject``."""
    caps, budgets = config.caps, config.budgets
    if kind is BudgetKind.SOURCE_REQUESTS_PER_DAY:
        return float(caps.source_request_limit(subject))
    if kind is BudgetKind.LLM_TURNS_PER_APPLICATION:
        known = budgets.max_turns_known_portal
        unknown = budgets.max_turns_unknown_portal
        if known_portal is None:
            return float(max(known, unknown))
        return float(known if known_portal else unknown)
    limits: dict[BudgetKind, float | None] = {
        BudgetKind.APPLICATIONS_PER_DAY: caps.applications_per_day,
        BudgetKind.EMAILS_PER_DAY: caps.emails_per_day,
        BudgetKind.LINKEDIN_ACTIONS_PER_DAY: caps.linkedin_actions_per_day,
        BudgetKind.NAUKRI_APPLICATIONS_PER_DAY: caps.naukri_applications_per_day,
        BudgetKind.NAUKRI_ACTIONS_PER_DAY: caps.naukri_actions_per_day,
        BudgetKind.POST_SCANS_PER_DAY: caps.post_scans_per_day,
        BudgetKind.INBOX_CHECKS_PER_DAY: caps.inbox_checks_per_day,
        BudgetKind.ACCOUNT_CREATIONS_PER_DAY: caps.account_creations_per_day,
        BudgetKind.INPUT_TOKENS_PER_APPLICATION: budgets.max_input_tokens_per_application,
        BudgetKind.OUTPUT_TOKENS_PER_APPLICATION: budgets.max_output_tokens_per_application,
        BudgetKind.OTP_READS_PER_FORM: caps.otp_reads_per_form,
        BudgetKind.ACTIVE_APPLICATIONS_PER_COMPANY: caps.active_applications_per_company,
        BudgetKind.CONTACTS_PER_COMPANY: caps.contacts_per_company,
        BudgetKind.INPUT_TOKENS_PER_RUN: budgets.max_input_tokens_per_run,
    }
    value = limits[kind]
    return None if value is None else float(value)


def local_day(moment: datetime, zone: ZoneInfo) -> str:
    """The member's local calendar date of ``moment`` as ``YYYY-MM-DD`` (S1)."""
    return moment.astimezone(zone).date().isoformat()


@dataclass(frozen=True, slots=True)
class ResolvedCharge:
    """A charge with its counter key fully decided by the policy."""

    kind: BudgetKind
    scope: BudgetScope
    period: str
    subject: str
    amount: float


def _subject(charge: BudgetCharge, scope: BudgetScope, opportunity_id: str | None) -> str:
    if scope is BudgetScope.DAY:
        return ""
    subject = (charge.subject or "").strip()
    if not subject and scope in {BudgetScope.APPLICATION, BudgetScope.FORM}:
        subject = opportunity_id or ""
    if not subject:
        msg = f"{charge.kind.value} is a per-{scope.value} budget and needs a subject"
        raise ValueError(msg)
    if scope is BudgetScope.COMPANY:
        subject = normalize_company(subject) or subject.lower()
    if scope is BudgetScope.SOURCE_DAY:
        subject = source_budget_key(subject)
    return subject


def resolve_charges(
    charges: Sequence[BudgetCharge],
    *,
    side_effect: SideEffectKind | None,
    opportunity_id: str | None,
    now: datetime,
    zone: ZoneInfo,
) -> list[ResolvedCharge]:
    """Add the mandatory charge, decide every counter key and merge duplicates."""
    wanted = list(charges)
    mandatory = MANDATORY_CHARGES.get(side_effect) if side_effect is not None else None
    if mandatory is not None and all(c.kind is not mandatory for c in wanted):
        wanted.append(BudgetCharge(kind=mandatory))
    merged: dict[tuple[BudgetKind, str, str], float] = {}
    scopes: dict[BudgetKind, BudgetScope] = {}
    day = local_day(now, zone)
    for charge in wanted:
        scope = BUDGET_SCOPES[charge.kind]
        period = day if scope in _DAILY else ""
        key = (charge.kind, period, _subject(charge, scope, opportunity_id))
        merged[key] = merged.get(key, 0.0) + charge.amount
        scopes[charge.kind] = scope
    return [
        ResolvedCharge(kind=k, scope=scopes[k], period=p, subject=s, amount=a)
        for (k, p, s), a in merged.items()
    ]
