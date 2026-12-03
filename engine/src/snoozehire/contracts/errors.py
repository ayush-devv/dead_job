"""Shared error types (R1, R2, S1, S3, S6, S7, H6, H7, T7, BF5, BF9, C3, SEC1, TM2).

Every engine error derives from :class:`SnoozeHireError` and carries a stable ``code``
so the spine, console and run report can group failures by reason (H5, PR-6).

Error messages must never contain secrets, OTP codes or passwords (SEC1, B4).
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

from .jobs import LifecycleState, ParkInfo, ParkReason

if TYPE_CHECKING:
    from .policy import AutonomyAction, BudgetKind, PolicyRefusal

__all__ = [
    "AccountHealthWarning",
    "AdapterError",
    "AlreadyApplied",
    "AutonomyDisabled",
    "Blocked",
    "BudgetExceeded",
    "ConfigError",
    "DomainNotAllowed",
    "DriverError",
    "FabricationDetected",
    "FailureKind",
    "GateRefusalCode",
    "GateRefused",
    "HeadlessRefused",
    "IdempotencyConflict",
    "InvalidStepOutput",
    "InvalidTransition",
    "KillSwitchEngaged",
    "MemberScopeViolation",
    "ModulePaused",
    "NotFound",
    "Parked",
    "PolicyRefused",
    "SecretUnavailable",
    "ServiceUnreachable",
    "SnoozeHireError",
    "ToolAuthError",
]


class FailureKind(StrEnum):
    """Failure taxonomy with backoff semantics (BF9)."""

    EXPIRED = "expired"
    """The posting or session is gone; do not retry."""
    RETRIABLE = "retriable"
    """Transient (network, 5xx, timeout); retry with backoff."""
    PERMANENT = "permanent"
    """Will fail again without a code or config change; park or record."""


class GateRefusalCode(StrEnum):
    """Why the browser submit gate refused an action (ADR-0005, R1, S3)."""

    SUBMIT_LIKE_CONTROL = "submit_like_control"
    ENTER_IN_FIELD = "enter_in_field"
    OFF_DOMAIN_NAVIGATION = "off_domain_navigation"
    OFF_DOMAIN_TYPING = "off_domain_typing"
    SCRIPT_NOT_ALLOWED = "script_not_allowed"
    GATE_CLOSED = "gate_closed"
    EVIDENCE_MISSING = "evidence_missing"
    ATS_LOOP_INCOMPLETE = "ats_loop_incomplete"
    ALREADY_SUBMITTED = "already_submitted"
    UNKNOWN_TARGET = "unknown_target"
    UPLOAD_NOT_ALLOWED = "upload_not_allowed"
    FORM_INCOMPLETE = "form_incomplete"
    """Browser validation would block Submit; refused before authorising, so the
    idempotency key is never spent on a no-op click."""
    STUCK = "stuck"
    """The same action was repeated without any page change (BF6)."""
    UNTRACED_ANSWER = "untraced_answer"
    """A model run entered a value no saved answer or contact detail gives (QA1, BF11):
    look it up with ``lookup_answer`` or park the job as ``needs_answer``."""


class SnoozeHireError(Exception):
    """Base class of every engine error. ``code`` is stable and machine-readable."""

    code: ClassVar[str] = "error"

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.__class__.__name__)
        self.message = message or self.__class__.__name__


class ConfigError(SnoozeHireError):
    """The configuration failed validation; ``issues`` lists each problem clearly (G2)."""

    code = "config_invalid"

    def __init__(self, message: str, issues: list[str] | None = None) -> None:
        super().__init__(message)
        self.issues: list[str] = list(issues or [])


class NotFound(SnoozeHireError):
    """A requested record does not exist for this member."""

    code = "not_found"


class MemberScopeViolation(SnoozeHireError):
    """An attempt to read or act on another member's data (TM2, TM9)."""

    code = "member_scope_violation"


class InvalidTransition(SnoozeHireError):
    """A lifecycle move that :data:`LIFECYCLE_TRANSITIONS` does not allow (E2, R3)."""

    code = "invalid_transition"

    def __init__(self, current: LifecycleState, target: LifecycleState) -> None:
        super().__init__(f"lifecycle transition {current.value} -> {target.value} is not allowed")
        self.current = current
        self.target = target


class AlreadyApplied(SnoozeHireError):
    """The site shows the member already applied to this job, outside SnoozeHire: there
    is nothing to do. The job is closed with this reason, never retried, and never
    counted as SnoozeHire's application (seen live: LinkedIn's "Application submitted"
    on jobs the member had applied to; they waited in Needs attention as "other")."""

    code = "already_applied"


class Parked(SnoozeHireError):
    """The job must wait for the member; carries a :class:`ParkInfo` (E2, B6, H9)."""

    code = "parked"
    default_reason: ClassVar[ParkReason] = ParkReason.OTHER

    def __init__(
        self,
        reason: ParkReason | None = None,
        detail: str = "",
        *,
        action: str | None = None,
        step: str | None = None,
        host: str | None = None,
    ) -> None:
        self.reason: ParkReason = reason or self.default_reason
        super().__init__(f"parked ({self.reason.value}): {detail}" if detail else self.reason.value)
        self.detail = detail
        self.action = action
        self.step = step
        self.host = host
        """For ``site_not_allowed``: the refused host, from the browser's record (S3)."""

    @property
    def info(self) -> ParkInfo:
        """The :class:`ParkInfo` to store on the opportunity."""
        return ParkInfo(
            reason=self.reason,
            detail=self.detail,
            action=self.action,
            step=self.step,
            host=self.host,
        )


class Blocked(Parked):
    """A bot wall, CAPTCHA or network block: park, never retry around it (BF5, B6, §5.3)."""

    code = "blocked"
    default_reason = ParkReason.BOT_WALL


class HeadlessRefused(Blocked):
    """The site dropped the background (headless) browser. The engine may open the job
    again in the standard, visible browser (ADR-0005's default), never a disguised one."""

    code = "headless_refused"


class AccountHealthWarning(SnoozeHireError):
    """A warning, restriction or re-verification page on a source account (S7, H7).

    Every module using that account must pause and notify; never work around it.
    """

    code = "account_health_warning"

    def __init__(self, source: str, detail: str = "") -> None:
        super().__init__(f"account warning on {source}: {detail}" if detail else source)
        self.source = source
        self.detail = detail


class BudgetExceeded(SnoozeHireError):
    """A cap or budget would be exceeded (S1, S6, T4, T7)."""

    code = "budget_exceeded"

    def __init__(self, kind: BudgetKind, *, limit: float, used: float, detail: str = "") -> None:
        text = f"{kind.value}: used {used:g} of {limit:g}"
        super().__init__(f"{text} ({detail})" if detail else text)
        self.kind = kind
        self.limit = limit
        self.used = used


class KillSwitchEngaged(SnoozeHireError):
    """The kill switch is on: every module stops immediately (H7)."""

    code = "kill_switch"

    def __init__(self, reason: str = "") -> None:
        super().__init__(f"kill switch engaged: {reason}" if reason else "kill switch engaged")
        self.reason = reason


class ModulePaused(SnoozeHireError):
    """A module is paused (manually or by an auto-pause trigger, H7)."""

    code = "module_paused"

    def __init__(self, module: str, reason: str = "") -> None:
        super().__init__(f"{module} is paused: {reason}" if reason else f"{module} is paused")
        self.module = module
        self.reason = reason


class AutonomyDisabled(SnoozeHireError):
    """The member turned off the autonomy switch for this action (H6)."""

    code = "autonomy_disabled"

    def __init__(self, action: AutonomyAction) -> None:
        super().__init__(f"autonomy is off for {action.value}")
        self.action = action


class IdempotencyConflict(SnoozeHireError):
    """The side effect's idempotency key was already used (R1, H2)."""

    code = "idempotency_conflict"

    def __init__(self, key: str) -> None:
        super().__init__(f"idempotency key already used: {key}")
        self.key = key


class PolicyRefused(SnoozeHireError):
    """The policy layer refused for a reason without a more specific error: dry run,
    not on the allowlist, suppressed contact, outside the run window (H4, S3, O6, H10)."""

    code = "policy_refused"

    def __init__(self, refusal: PolicyRefusal, detail: str = "") -> None:
        super().__init__(f"{refusal.value}: {detail}" if detail else refusal.value)
        self.refusal = refusal
        self.detail = detail


class GateRefused(SnoozeHireError):
    """The browser submit gate refused an action (ADR-0005, R1, S3)."""

    code = "gate_refused"

    def __init__(self, refusal: GateRefusalCode, detail: str = "") -> None:
        super().__init__(f"{refusal.value}: {detail}" if detail else refusal.value)
        self.refusal = refusal
        self.detail = detail


class DomainNotAllowed(GateRefused):
    """Navigation or typing outside the job's pinned domains (ADR-0005, S3)."""

    code = "domain_not_allowed"

    def __init__(self, host: str, *, typing: bool = False) -> None:
        refusal = (
            GateRefusalCode.OFF_DOMAIN_TYPING if typing else GateRefusalCode.OFF_DOMAIN_NAVIGATION
        )
        super().__init__(refusal, f"host {host!r} is not pinned for this job")
        self.host = host


class FabricationDetected(SnoozeHireError):
    """Tailored output contains something not in the fact bank (C3, BF8, QA1, PR-1)."""

    code = "fabrication_detected"

    def __init__(self, violations: list[str]) -> None:
        super().__init__(f"{len(violations)} fabrication violation(s)")
        self.violations = list(violations)


class SecretUnavailable(SnoozeHireError):
    """A secret is missing or cannot be decrypted. Never include the secret (SEC1)."""

    code = "secret_unavailable"


class ServiceUnreachable(SnoozeHireError):
    """A service could not be reached at all (no network, DNS failing, the machine just
    woke up). A scheduled run then skips this time instead of failing; nothing was done."""

    code = "service_unreachable"


class ToolAuthError(SnoozeHireError):
    """A tool call with a missing, invalid, expired or out-of-scope job token (TM9, S3)."""

    code = "tool_auth"


class DriverError(SnoozeHireError):
    """The brain driver could not run a step (ADR-0001)."""

    code = "driver_error"


class InvalidStepOutput(DriverError):
    """A step's structured output did not match its declared schema."""

    code = "invalid_step_output"


class AdapterError(SnoozeHireError):
    """A source or apply adapter failed; ``kind`` drives retry or parking (BF9, R2, R4)."""

    code = "adapter_error"

    def __init__(self, adapter: str, kind: FailureKind, detail: str = "") -> None:
        super().__init__(f"{adapter} failed ({kind.value}): {detail}" if detail else adapter)
        self.adapter = adapter
        self.kind = kind
        self.detail = detail
