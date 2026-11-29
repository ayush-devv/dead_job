"""Policy gate for OTP mailbox reads (B4, BF4, H6, H7, BUILD_BRIEF rule 3).

Every OTP read is a :attr:`SideEffectKind.FETCH_OTP` side effect: before each read the
connector asks the gate, which authorises it with the policy layer (kill switch, pauses,
the member's OTP autonomy switch and the per-form read budget). A refused read raises the
policy error and no IMAP connection is made.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from snoozehire.contracts.connectors import OtpRequest
from snoozehire.contracts.policy import (
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PolicyService,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)

__all__ = ["OtpReadGate", "PolicyOtpGate", "form_subject"]


def form_subject(request: OtpRequest) -> str:
    """The per-form budget subject: the opportunity plus the form that asked (BF4)."""
    return f"{request.opportunity_id}:{request.form_id or 'form'}"


@runtime_checkable
class OtpReadGate(Protocol):
    """Authorises one OTP mailbox read; raises a policy error to refuse it."""

    async def before_read(self, request: OtpRequest, read_index: int) -> None:
        """Called right before read ``read_index`` (0-based); raise to refuse."""
        ...


class PolicyOtpGate:
    """:class:`OtpReadGate` backed by the :class:`PolicyService` (rule 3).

    Each read charges one :attr:`BudgetKind.OTP_READS_PER_FORM` for the form, so a form
    gets at most ``caps.otp_reads_per_form`` reads (default 2) even across retries.
    """

    def __init__(self, policy: PolicyService, *, module: ModuleName = ModuleName.APPLY) -> None:
        self._policy = policy
        self._module = module

    async def before_read(self, request: OtpRequest, read_index: int) -> None:
        """Authorise the read with the policy layer and record it as done."""
        side_effect = SideEffectRequest(
            kind=SideEffectKind.FETCH_OTP,
            member_id=request.member_id,
            module=self._module,
            opportunity_id=request.opportunity_id,
            charges=[
                BudgetCharge(kind=BudgetKind.OTP_READS_PER_FORM, subject=form_subject(request))
            ],
            autonomy=AutonomyAction.OTP,
            reason=f"otp read {read_index + 1} for {request.form_id or 'form'}",
        )
        auth = await self._policy.authorize(side_effect)
        # A read is consumed once attempted, even if the mailbox turns out to be down.
        await self._policy.complete(auth, SideEffectOutcome.DONE)
