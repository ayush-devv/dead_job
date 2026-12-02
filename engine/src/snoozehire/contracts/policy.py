"""The policy layer contract: caps, budgets, idempotency, kill switch, autonomy (R1, H2,
H6, H7, S1, S6, S7, T4, T7, PR-4, PR-6).

**Every side effect goes through the policy layer** (BUILD_BRIEF rule 3). The flow is::

    decision = await policy.check(request)          # optional dry check (console, planning)
    auth = await policy.authorize(request)          # atomically: kill switch, pause,
                                                    # autonomy, caps, reserve idempotency key
    ...perform the side effect...
    await policy.complete(auth, SideEffectOutcome.DONE)   # or NOT_PERFORMED / UNCERTAIN

Idempotency keys are deterministic (:class:`IdempotencyKey`) and backed by a unique
database constraint in the store, so a second submit or send for the same job or
contact is refused even across overlapping runs and crashes (R1, H3).

Implemented by ``snoozehire.policy`` (core).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol, Self, runtime_checkable

from pydantic import AwareDatetime, Field, JsonValue, PositiveFloat, model_validator

from ._base import ContractModel, FrozenContractModel, Identifier, MemberId, OpportunityId, utc_now
from .driver import Usage

__all__ = [
    "BUDGET_SCOPES",
    "AuditEvent",
    "AuditSink",
    "Authorization",
    "AutonomyAction",
    "BudgetCharge",
    "BudgetKind",
    "BudgetScope",
    "IdempotencyKey",
    "KillSwitch",
    "KillSwitchState",
    "ModuleName",
    "PauseReason",
    "PolicyDecision",
    "PolicyRefusal",
    "PolicyService",
    "SelfNotice",
    "SideEffectKind",
    "SideEffectOutcome",
    "SideEffectRequest",
]


class SideEffectKind(StrEnum):
    """Side effects that must pass the policy layer (H2, R1, ADR-0001 design rule 2)."""

    SUBMIT_APPLICATION = "submit_application"
    SEND_EMAIL = "send_email"
    CREATE_ACCOUNT = "create_account"
    FETCH_OTP = "fetch_otp"
    FILL_CREDENTIAL = "fill_credential"
    LINKEDIN_ACTION = "linkedin_action"


_KEYED_SIDE_EFFECTS = frozenset(
    {SideEffectKind.SUBMIT_APPLICATION, SideEffectKind.SEND_EMAIL, SideEffectKind.CREATE_ACCOUNT}
)


class AutonomyAction(StrEnum):
    """Per-action autonomy switches (H6). Defaults live in the config (contracts.config)."""

    SUBMIT = "submit"
    OTP = "otp"
    ACCOUNT_CREATION = "account_creation"
    PORTAL_SIGN_IN = "portal_sign_in"
    OUTREACH_SEND = "outreach_send"


class ModuleName(StrEnum):
    """Engine modules that can be paused individually (H7)."""

    APPLY = "apply"
    DISCOVERY = "discovery"
    COLLECTOR = "collector"
    OUTREACH = "outreach"
    MONITOR = "monitor"
    INBOX = "inbox"


class PauseReason(StrEnum):
    """Why a module paused itself or was paused (H7)."""

    MANUAL = "manual"
    LINKEDIN_WARNING = "linkedin_warning"
    BOUNCE_THRESHOLD = "bounce_threshold"
    BUDGET_STOP = "budget_stop"
    ADAPTER_FAILURES = "adapter_failures"
    TOKEN_INVALID = "token_invalid"  # noqa: S105 - an enum label, not a secret
    OUTSIDE_RUN_WINDOW = "outside_run_window"
    NAUKRI_WARNING = "naukri_warning"
    """Naukri showed a CAPTCHA, "unusual activity" or a block: applying waits for the
    member (S7)."""


class BudgetScope(StrEnum):
    """What a budget counter is keyed by."""

    DAY = "day"
    """Per member, per local calendar day in the member's time zone (S1)."""
    APPLICATION = "application"
    """Per opportunity (T7)."""
    FORM = "form"
    """Per application form (BF4)."""
    COMPANY = "company"
    """Per normalised company within the cooldown period (A8, O7)."""
    RUN = "run"
    """Per scheduled run (T4)."""
    SOURCE_DAY = "source_day"
    """Per member, per local calendar day, per source (S1): one counter for each JobSpy
    board and each public ATS API, keyed by the normalised source name."""


class BudgetKind(StrEnum):
    """Every cap and budget the policy layer enforces (S1, S6, T4, T7, A8, O7, BF4)."""

    APPLICATIONS_PER_DAY = "applications_per_day"
    EMAILS_PER_DAY = "emails_per_day"
    LINKEDIN_ACTIONS_PER_DAY = "linkedin_actions_per_day"
    POST_SCANS_PER_DAY = "post_scans_per_day"
    INBOX_CHECKS_PER_DAY = "inbox_checks_per_day"
    ACCOUNT_CREATIONS_PER_DAY = "account_creations_per_day"
    LLM_TURNS_PER_APPLICATION = "llm_turns_per_application"
    INPUT_TOKENS_PER_APPLICATION = "input_tokens_per_application"
    OUTPUT_TOKENS_PER_APPLICATION = "output_tokens_per_application"
    OTP_READS_PER_FORM = "otp_reads_per_form"
    ACTIVE_APPLICATIONS_PER_COMPANY = "active_applications_per_company"
    CONTACTS_PER_COMPANY = "contacts_per_company"
    INPUT_TOKENS_PER_RUN = "input_tokens_per_run"
    SOURCE_REQUESTS_PER_DAY = "source_requests_per_day"
    """Requests to one non-LinkedIn discovery source a day (S1); ``subject`` names the
    source (``jobspy_naukri``, ``ats_greenhouse``...)."""
    NAUKRI_APPLICATIONS_PER_DAY = "naukri_applications_per_day"
    """Applications sent inside Naukri a day, charged at its Apply click (also counted
    in ``applications_per_day``); Naukri's own limit is 50."""
    NAUKRI_ACTIONS_PER_DAY = "naukri_actions_per_day"
    """Pages opened and actions taken on naukri.com a day, search and apply alike (S1)."""


BUDGET_SCOPES: dict[BudgetKind, BudgetScope] = {
    BudgetKind.NAUKRI_APPLICATIONS_PER_DAY: BudgetScope.DAY,
    BudgetKind.NAUKRI_ACTIONS_PER_DAY: BudgetScope.DAY,
    BudgetKind.APPLICATIONS_PER_DAY: BudgetScope.DAY,
    BudgetKind.EMAILS_PER_DAY: BudgetScope.DAY,
    BudgetKind.LINKEDIN_ACTIONS_PER_DAY: BudgetScope.DAY,
    BudgetKind.POST_SCANS_PER_DAY: BudgetScope.DAY,
    BudgetKind.INBOX_CHECKS_PER_DAY: BudgetScope.DAY,
    BudgetKind.ACCOUNT_CREATIONS_PER_DAY: BudgetScope.DAY,
    BudgetKind.LLM_TURNS_PER_APPLICATION: BudgetScope.APPLICATION,
    BudgetKind.INPUT_TOKENS_PER_APPLICATION: BudgetScope.APPLICATION,
    BudgetKind.OUTPUT_TOKENS_PER_APPLICATION: BudgetScope.APPLICATION,
    BudgetKind.OTP_READS_PER_FORM: BudgetScope.FORM,
    BudgetKind.ACTIVE_APPLICATIONS_PER_COMPANY: BudgetScope.COMPANY,
    BudgetKind.CONTACTS_PER_COMPANY: BudgetScope.COMPANY,
    BudgetKind.INPUT_TOKENS_PER_RUN: BudgetScope.RUN,
    BudgetKind.SOURCE_REQUESTS_PER_DAY: BudgetScope.SOURCE_DAY,
}
"""How each budget is keyed. Every :class:`BudgetKind` has exactly one scope."""


class PolicyRefusal(StrEnum):
    """Why the policy layer refused a side effect (PR-6)."""

    KILL_SWITCH = "kill_switch"
    PAUSED = "paused"
    AUTONOMY_OFF = "autonomy_off"
    CAP_REACHED = "cap_reached"
    DUPLICATE = "duplicate"
    OUTSIDE_RUN_WINDOW = "outside_run_window"
    NOT_ALLOWLISTED = "not_allowlisted"
    SUPPRESSED = "suppressed"
    DRY_RUN = "dry_run"


class SideEffectOutcome(StrEnum):
    """How an authorised side effect ended, passed to :meth:`PolicyService.complete`."""

    DONE = "done"
    """It happened: the idempotency key stays consumed."""
    NOT_PERFORMED = "not_performed"
    """It provably did not happen: release the key and refund the charges."""
    UNCERTAIN = "uncertain"
    """Unknown (BF2 ``unknown``): keep the key consumed; re-check, never retry blindly."""


# --------------------------------------------------------------------------- idempotency


def _digest(parts: Sequence[str]) -> str:
    joined = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()[:40]


class IdempotencyKey(FrozenContractModel, frozen=True):
    """A deterministic key for one side effect (R1, H2, ADR-0006).

    The same logical action always yields the same :attr:`value`, so a unique
    constraint on it makes duplicates impossible. Use the ``for_*`` constructors.
    """

    kind: SideEffectKind
    member_id: MemberId
    parts: tuple[str, ...] = Field(min_length=1)

    @property
    def value(self) -> str:
        """The string stored under a unique constraint: ``<kind>:<member>:<digest>``."""
        return f"{self.kind.value}:{self.member_id}:{_digest(self.parts)}"

    def __str__(self) -> str:
        return self.value

    @classmethod
    def for_submit(cls, member_id: MemberId, opportunity_id: OpportunityId) -> IdempotencyKey:
        """Key for submitting the application of one opportunity (R1, A6)."""
        return cls(
            kind=SideEffectKind.SUBMIT_APPLICATION,
            member_id=member_id,
            parts=("opportunity", opportunity_id),
        )

    @classmethod
    def for_email(
        cls, member_id: MemberId, contact_id: Identifier, campaign: str, sequence: int = 0
    ) -> IdempotencyKey:
        """Key for one email to one contact: ``sequence`` 0 is the first mail, 1 the
        follow-up (O4, O5, O7)."""
        if sequence < 0:
            msg = "sequence must be >= 0"
            raise ValueError(msg)
        return cls(
            kind=SideEffectKind.SEND_EMAIL,
            member_id=member_id,
            parts=("contact", contact_id, "campaign", campaign, "seq", str(sequence)),
        )

    @classmethod
    def for_account(cls, member_id: MemberId, host: str) -> IdempotencyKey:
        """Key for creating a portal account on one host (B3)."""
        return cls(
            kind=SideEffectKind.CREATE_ACCOUNT,
            member_id=member_id,
            parts=("host", host.strip().lower()),
        )


# --------------------------------------------------------------------------- requests


class BudgetCharge(ContractModel):
    """One amount to charge against a budget. ``subject`` keys company/form budgets."""

    kind: BudgetKind
    amount: PositiveFloat = 1.0
    subject: str | None = Field(
        default=None,
        description=(
            "Normalised company (COMPANY scope), form ID (FORM), run ID (RUN), source "
            "name (SOURCE_DAY)."
        ),
    )


class SelfNotice(StrEnum):
    """A ``send_email`` that only notifies the member at their own address (E6, H7)."""

    ROUTINE = "routine"
    """An ordinary notification (offer, digest...): the kill switch and pauses apply."""
    SAFETY = "safety"
    """A safety alert (kill switch, pause, invalid token). It must reach the member while
    everything else is stopped, so the kill switch and pauses do not hold it (H7)."""


class SideEffectRequest(ContractModel):
    """A request to perform one side effect (R1, H2, H6, S1, S6)."""

    kind: SideEffectKind
    member_id: MemberId
    module: ModuleName
    opportunity_id: OpportunityId | None = None
    idempotency_key: IdempotencyKey | None = None
    charges: list[BudgetCharge] = Field(default_factory=list[BudgetCharge])
    autonomy: AutonomyAction | None = None
    dry_run: bool = False
    reason: str = Field(default="", description="Why, for the audit log (PR-6).")
    recipient: str | None = Field(
        default=None,
        max_length=320,
        description=(
            "The email address of a send_email side effect, so the suppression and "
            "allowlist checks (O6, ADR-0006) need not parse the idempotency key."
        ),
    )
    self_notice: SelfNotice | None = Field(
        default=None,
        description=(
            "Set for a notification mailed to the member's own address (E6, H7). The "
            "policy grants it only when ``recipient`` is the member's configured "
            "``mail.address``. It is not an outreach email: no ``emails_per_day`` charge "
            "(S6) and no ``outreach_send`` switch. The key is still reserved and the "
            "request audited. ``safety`` alerts also pass the kill switch and pauses."
        ),
    )

    @model_validator(mode="after")
    def _keyed(self) -> Self:
        if self.kind in _KEYED_SIDE_EFFECTS and self.idempotency_key is None:
            msg = f"{self.kind.value} requires an idempotency_key (H2)"
            raise ValueError(msg)
        if self.idempotency_key is not None:
            if self.idempotency_key.kind is not self.kind:
                msg = "idempotency_key.kind must match the request kind"
                raise ValueError(msg)
            if self.idempotency_key.member_id != self.member_id:
                msg = "idempotency_key.member_id must match the request member (TM2)"
                raise ValueError(msg)
        if self.self_notice is not None and (
            self.kind is not SideEffectKind.SEND_EMAIL
            or not self.recipient
            or self.charges
            or self.autonomy is not None
        ):
            msg = "a self_notice is a send_email with a recipient, no charges and no autonomy"
            raise ValueError(msg)
        return self


class PolicyDecision(ContractModel):
    """The answer of :meth:`PolicyService.check` and budget charges."""

    allowed: bool
    refusal: PolicyRefusal | None = None
    detail: str = ""
    remaining: dict[BudgetKind, float] = Field(default_factory=dict[BudgetKind, float])

    @model_validator(mode="after")
    def _refusal_iff_refused(self) -> Self:
        if self.allowed == (self.refusal is not None):
            msg = "a refused decision needs a refusal code, an allowed one must not have one"
            raise ValueError(msg)
        return self


class Authorization(ContractModel):
    """Proof that :meth:`PolicyService.authorize` granted a side effect."""

    id: Identifier
    request: SideEffectRequest
    granted_at: AwareDatetime = Field(default_factory=utc_now)


class KillSwitchState(ContractModel):
    """Kill switch state, global (``member_id`` None) or for one member (H7)."""

    engaged: bool
    member_id: MemberId | None = None
    reason: str = ""
    actor: str = ""
    changed_at: AwareDatetime = Field(default_factory=utc_now)


class AuditEvent(ContractModel):
    """One audited action: a side effect, an admin or member action, a refusal (PR-6,
    H5, SEC4). Never put secrets in ``details`` (SEC1)."""

    member_id: MemberId | None
    actor: str = Field(description="'engine', 'driver', 'member:<id>', 'admin:<id>'.")
    action: str
    target: str = ""
    outcome: str = ""
    reason: str = ""
    details: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    at: AwareDatetime = Field(default_factory=utc_now)


# --------------------------------------------------------------------------- protocols


@runtime_checkable
class KillSwitch(Protocol):
    """One command stops every module immediately (H7)."""

    async def engage(
        self, *, member_id: MemberId | None, reason: str, actor: str
    ) -> KillSwitchState:
        """Engage globally (``member_id`` None) or for one member."""
        ...

    async def release(self, *, member_id: MemberId | None, actor: str) -> KillSwitchState:
        """Release the switch at the same scope."""
        ...

    async def is_engaged(self, member_id: MemberId) -> bool:
        """True when the global switch or ``member_id``'s switch is engaged."""
        ...

    async def state(self, member_id: MemberId | None) -> KillSwitchState:
        """The switch at exactly one scope: global (``member_id`` None) or one member's
        own switch, without folding in the other scope (admin page, H7)."""
        ...


@runtime_checkable
class PolicyService(Protocol):
    """Code-enforced policy for every side effect (R1, H2, H6, H7, S1, S6, T4, T7)."""

    @property
    def kill_switch(self) -> KillSwitch:
        """The kill switch (H7)."""
        ...

    async def check(self, request: SideEffectRequest) -> PolicyDecision:
        """Report whether ``request`` would be allowed now, without consuming anything."""
        ...

    async def authorize(self, request: SideEffectRequest) -> Authorization:
        """Atomically check the kill switch, pauses, autonomy, caps and run window, charge
        the budgets and reserve the idempotency key.

        Raises :class:`~snoozehire.contracts.errors.KillSwitchEngaged`,
        :class:`~snoozehire.contracts.errors.ModulePaused`,
        :class:`~snoozehire.contracts.errors.AutonomyDisabled`,
        :class:`~snoozehire.contracts.errors.BudgetExceeded`,
        :class:`~snoozehire.contracts.errors.IdempotencyConflict` or
        :class:`~snoozehire.contracts.errors.PolicyRefused` (dry run, outside the run
        window, not allowlisted, suppressed). A ``dry_run`` request is never authorised
        (H4).
        """
        ...

    async def complete(self, authorization: Authorization, outcome: SideEffectOutcome) -> None:
        """Record how the side effect ended (consume or release the key)."""
        ...

    async def key_status(self, member_id: MemberId, key: IdempotencyKey | str) -> str | None:
        """The state of one of the member's idempotency keys: ``"reserved"`` (authorised,
        not completed yet), ``"done"``, ``"uncertain"`` (BF2 ``unknown``) or None when
        the key is unused. A key that stays ``reserved`` after its run ended means the
        process died between :meth:`authorize` and :meth:`complete` (H3, R1)."""
        ...

    async def authorization_for_key(
        self, member_id: MemberId, key: IdempotencyKey | str
    ) -> Authorization | None:
        """Rebuild the grant that holds ``key`` (None when unused or another member's), so
        a crash-interrupted side effect can be finished with :meth:`complete` once a
        re-check (BF2) or the member knows how it ended (H3, H9)."""
        ...

    async def record_performed(self, request: SideEffectRequest) -> bool:
        """Consume ``request``'s idempotency key for a side effect that **already
        happened** without an authorisation, e.g. an unplanned submit caught by the BF2
        backstop (ADR-0005, R1).

        Never refused by the kill switch, a pause, autonomy, dry run, the run window or a
        cap: the action is done, so the key must be used and the budgets must count it
        (they may go over their limit). Returns False when the key was already reserved
        or used. Audited as ``policy.record_performed``.
        """
        ...

    async def charge(
        self, member_id: MemberId, module: ModuleName, charges: Sequence[BudgetCharge]
    ) -> PolicyDecision:
        """Charge budgets for a non-keyed action, e.g. one LinkedIn page action (S1).

        Refuses (without charging) when the kill switch is on, the module is paused or
        any budget would be exceeded. The T4 run budget is charged here as
        ``BudgetCharge(kind=INPUT_TOKENS_PER_RUN, subject=<run id>)`` and enforced against
        ``ModelBudgetConfig.max_input_tokens_per_run`` (None means unlimited). Refusing
        that budget also pauses ``module`` with ``budget_stop`` until the member's next
        local midnight (T4, H7); callers only stop their run and must not pause again
        (a pause without ``until`` would replace the expiry).
        """
        ...

    async def record_usage(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        usage: Usage,
        *,
        known_portal: bool,
    ) -> PolicyDecision:
        """Add model usage to the opportunity's T7 budget; refused means park the job.

        ``Usage()`` (all zeros) is a read-only probe: it changes no counter and returns
        the current T7 decision, so a resumed job learns whether it is already over
        budget before it spends anything (spine ``plan`` step, ``MeteredDriver.sync``).
        """
        ...

    async def reset_application_budget(
        self, member_id: MemberId, opportunity_id: OpportunityId, *, actor: str
    ) -> None:
        """The member gives one job a fresh T7 budget ("try again"): its per-application
        counters start from zero; the usage already recorded stays in the history and
        still counts for the run and daily budgets. Audited."""
        ...

    async def pause(
        self,
        member_id: MemberId,
        module: ModuleName | None,
        reason: PauseReason,
        detail: str = "",
        *,
        until: AwareDatetime | None = None,
        actor: str = "engine",
    ) -> None:
        """Pause one module (or all, ``module`` None) for a member, and notify (H7, E6).

        ``until`` makes the pause lift itself (the T4 budget stop pauses until the
        member's next local midnight); ``actor`` is recorded in the audit log."""
        ...

    async def resume(self, member_id: MemberId, module: ModuleName | None) -> None:
        """Lift a pause at exactly that scope: ``module`` None lifts only the all-modules
        pause, never a pause of one module."""
        ...

    async def paused_reason(self, member_id: MemberId, module: ModuleName) -> PauseReason | None:
        """Return why ``module`` is paused for ``member_id``, or None when it runs."""
        ...


@runtime_checkable
class AuditSink(Protocol):
    """Append-only audit log (PR-6, SEC4). Implemented by core."""

    async def record(self, event: AuditEvent) -> None:
        """Append ``event``."""
        ...
