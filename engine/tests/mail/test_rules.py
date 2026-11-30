"""Rule pre-classifier (E3, QA3, B4)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from snoozehire.contracts.connectors import MailMessage, MessageClass
from snoozehire.mail.rules import HIGH_RECALL_CLASSES, classify_by_rules

AT = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)


def _m(
    subject: str,
    text: str = "",
    *,
    sender: str = "no-reply@greenhouse-mail.io",
    headers: dict[str, str] | None = None,
) -> MailMessage:
    return MailMessage(
        message_id="<x@example.com>",
        from_address=sender,
        subject=subject,
        received_at=AT,
        text=text,
        headers=headers or {},
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            _m("Your offer from Globex Labs", "We are pleased to extend an offer of employment."),
            MessageClass.OFFER,
        ),
        (
            _m(
                "Update on your application",
                "Unfortunately, we have decided to move forward with other candidates.",
            ),
            MessageClass.REJECTION,
        ),
        (
            _m(
                "Next step: online assessment",
                "Please complete the HackerRank test within 72 hours.",
            ),
            MessageClass.ASSESSMENT,
        ),
        (_m("Coding challenge", "Your Codility link is ready."), MessageClass.ASSESSMENT),
        (
            _m("Interview invitation", "We would like to invite you to an interview next week."),
            MessageClass.INTERVIEW,
        ),
        (
            _m("Let's talk", "Please share your availability for a 30 minute call."),
            MessageClass.INTERVIEW,
        ),
        (
            _m("Action required: complete your application", "A few questions are missing."),
            MessageClass.ACTION_NEEDED,
        ),
        (
            _m("Your application was viewed by Initech", "", sender="jobs-noreply@linkedin.com"),
            MessageClass.APPLICATION_VIEWED,
        ),
        (
            _m("Thanks for applying to Acme Careers Testbed", "We received your application."),
            MessageClass.ACKNOWLEDGEMENT,
        ),
        (
            _m("Delivery Status Notification (Failure)", "", sender="mailer-daemon@googlemail.com"),
            MessageClass.BOUNCE,
        ),
        (
            _m("Out of office", "I am away until Monday.", sender="hr@initech.example"),
            MessageClass.AUTO_REPLY,
        ),
        (
            _m(
                "Re: Backend role",
                "Thanks",
                sender="hr@initech.example",
                headers={"Auto-Submitted": "auto-replied"},
            ),
            MessageClass.AUTO_REPLY,
        ),
        (
            _m("Re: Backend role", "Please remove me from your list.", sender="hr@initech.example"),
            MessageClass.OPT_OUT,
        ),
        (_m("Your verification code", "Your verification code is 482913"), MessageClass.OTP),
        (
            _m(
                "30 new jobs for you",
                "Backend Engineer at ...",
                sender="jobalerts-noreply@linkedin.com",
            ),
            MessageClass.JOB_ALERT,
        ),
        (_m("Black Friday sale: 50% off", "", sender="deals@shop.example"), MessageClass.OTHER),
    ],
)
def test_rule_classes(message: MailMessage, expected: MessageClass) -> None:
    verdict = classify_by_rules(message)
    assert verdict.classification is expected
    assert verdict.decisive


def test_rejection_mentioning_interview_is_rejection() -> None:
    text = "Thank you for taking the time to interview with us. Unfortunately, we will not be moving forward."
    assert classify_by_rules(_m("Your interview", text)).classification is MessageClass.REJECTION


def test_boilerplate_below_the_head_does_not_decide() -> None:
    text = (
        "Thanks for applying. We received your application."
        + " filler" * 200
        + " we would like to invite you to an interview"
    )
    assert (
        classify_by_rules(_m("Application received", text)).classification
        is MessageClass.ACKNOWLEDGEMENT
    )


def test_assessment_with_access_code_is_not_hidden_as_otp() -> None:
    text = "Please complete the online assessment on HackerRank. Your access code is 7781."
    verdict = classify_by_rules(_m("Assessment invitation", text))
    assert verdict.classification is MessageClass.ASSESSMENT
    assert not verdict.noise


def test_otp_is_noise_and_decisive() -> None:
    verdict = classify_by_rules(_m("Sign in", "Your one-time passcode is 112233."))
    assert verdict.classification is MessageClass.OTP
    assert verdict.noise


def test_otp_phrase_without_code_is_not_otp() -> None:
    verdict = classify_by_rules(_m("About your OTP settings", "We changed how verification works."))
    assert verdict.classification is not MessageClass.OTP


def test_weak_verdicts_for_open_cases() -> None:
    person = classify_by_rules(
        _m(
            "Quick question",
            "I saw your profile and have a backend role in mind.",
            sender="priya@initech.example",
        )
    )
    assert person.classification is MessageClass.RECRUITER_MESSAGE
    assert not person.decisive
    ats = classify_by_rules(_m("Your candidate portal", "Hello Asha"))
    assert ats.classification is MessageClass.ACKNOWLEDGEMENT
    assert not ats.decisive
    other = classify_by_rules(_m("Hello", "Just checking in", sender="news@club.example"))
    assert other.classification is MessageClass.OTHER
    assert not other.decisive


def test_auto_generated_ats_mail_is_not_an_auto_reply() -> None:
    message = _m(
        "Thanks for applying",
        "We received your application.",
        headers={"Auto-Submitted": "auto-generated"},
    )
    assert classify_by_rules(message).classification is MessageClass.ACKNOWLEDGEMENT


def test_high_recall_classes() -> None:
    assert {
        MessageClass.OFFER,
        MessageClass.INTERVIEW,
        MessageClass.ASSESSMENT,
    } == HIGH_RECALL_CLASSES


def test_positive_mail_with_rejection_words_is_not_a_rejection() -> None:
    forward = classify_by_rules(
        _m("Good news", "We have decided to move you forward to the interview stage.")
    )
    assert forward.classification is MessageClass.INTERVIEW
    moved = classify_by_rules(
        _m("Change", "Unfortunately, we need to reschedule your interview to Tuesday.")
    )
    assert moved.classification is MessageClass.INTERVIEW


def test_ambiguous_rejection_is_weak_and_below_the_terminal_bar() -> None:
    verdict = classify_by_rules(
        _m(
            "Your application",
            "Unfortunately, after careful review, we will go another way.",
            sender="hr@initech.example",
        )
    )
    assert verdict.classification is MessageClass.REJECTION
    assert not verdict.decisive
    assert verdict.confidence < 0.85


def test_job_offer_newsletter_is_not_an_offer() -> None:
    verdict = classify_by_rules(
        _m(
            "Job offers and career tips newsletter",
            "How to compare job offers.",
            sender="news@devweekly.example",
        )
    )
    assert verdict.classification is not MessageClass.OFFER


def test_magic_link_mail_is_otp_noise() -> None:
    message = MailMessage(
        message_id="<v@x>",
        from_address="no-reply@greenhouse-mail.io",
        subject="Verify your email",
        received_at=AT,
        text="Click: https://boards.greenhouse.io/verify?token=abcdefghijklmnopqrstuvwxyz0123",
    )
    verdict = classify_by_rules(message)
    assert verdict.classification is MessageClass.OTP
    assert verdict.noise


@pytest.mark.parametrize(
    "subject",
    [
        "[SnoozeHire] Assessment: Online Assessment stage for Acme",
        "[SnoozeHire] Offer: [SnoozeHire] Offer: Your offer from Globex Labs",
        "Re: [SnoozeHire] Interview: Schedule your interview",
        "Fwd: [snoozehire] Daily summary for 2026-11-30",
    ],
)
def test_own_alerts_are_noise_so_they_are_never_alerted_again(subject: str) -> None:
    # Alerts go to the member's own inbox; read back as job mail they were alerted again
    # on every mail-monitor tick, each time with one more "[SnoozeHire]" in the subject.
    verdict = classify_by_rules(
        _m(subject, "We invite you to complete the online assessment.", sender="asha@example.com")
    )
    assert verdict.noise
    assert verdict.decisive
    assert verdict.rule == "own_notice"


@pytest.mark.parametrize(
    "subject",
    [
        "Save up to ₹8,000 with your offer from Google Play",
        "Your exclusive offer: 20% off Pixel phones",
        "Limited-time deal: your offer from Example Store ends soon",
        "Get cashback with your offer from ExamplePay",
    ],
)
def test_shop_promotions_with_offer_words_are_noise(subject: str) -> None:
    verdict = classify_by_rules(_m(subject, "Shop now.", sender="store-noreply@example.com"))
    assert verdict.classification is not MessageClass.OFFER
    assert verdict.noise


def test_real_offer_subjects_are_still_offers() -> None:
    for subject in (
        "Your offer from Globex Labs",
        "Offer letter - Software Engineer II",
        "Your offer details",
    ):
        verdict = classify_by_rules(_m(subject, "We are pleased to extend an offer."))
        assert verdict.classification is MessageClass.OFFER, subject
