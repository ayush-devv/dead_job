"""BF7/S4 hard stops on payment words: payment data and fees stop, a question about the
candidate's work with payment systems does not (seen live)."""

from __future__ import annotations

import pytest

from snoozehire.adapters.fields import sensitive_reason
from snoozehire.contracts.jobs import ParkReason


@pytest.mark.parametrize(
    "label",
    [
        "Do you have backend engineering experience building or integrating payment systems "
        "(e.g., cards, transactions, wallets, payment processors, remittance)?",
        "Have you worked with payment gateways such as Stripe or Razorpay?",
        "Describe your knowledge of credit card processing (PCI DSS)",
        "Years of experience in the payments domain",
    ],
)
def test_questions_about_work_with_payments_are_ordinary(label: str) -> None:
    assert sensitive_reason(label) is None


@pytest.mark.parametrize(
    "label",
    [
        "Card number",
        "CVV",
        "UPI ID",
        "Pay the application fee",
        "Processing fee (required)",
        "Payment details",
        "Credit card",
        "Debit card used for the payment",
        # Payment data stays a hard stop even when an experience word is nearby.
        "Card number (to verify your experience)",
        # Scam forms dress a payment up as training or a kit: never an experience question.
        "Payment for the skill development kit",
        "Payment for profile building",
        "Registration fee",
        "Refundable deposit for the training (experienced candidates)",
    ],
)
def test_payment_data_and_fees_stay_a_hard_stop(label: str) -> None:
    assert sensitive_reason(label) is ParkReason.SCAM_SUSPECTED


def test_bank_account_stays_sensitive() -> None:
    assert sensitive_reason("Bank account number") is ParkReason.SENSITIVE_FIELD
