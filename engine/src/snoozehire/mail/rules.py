"""Rule-based pre-classifier for job mail (E3, QA3, B4, S3).

Rules run first, on the subject plus the start of the body (where the decision is
stated; boilerplate further down such as "if selected for an interview" must not
decide). A *decisive* verdict is final and the message never reaches a model run:

* the high-recall classes (offer, interview, assessment, QA3) when a clear phrase or a
  known assessment platform appears,
* OTP and verification mail, which must never enter a model's context (B4, SEC1),
* bounces, auto-replies, opt-outs, job alerts and marketing noise,
* account-security notices (new device, password reset, sign-in alert), read in the
  subject only: they are about the member's account, never an application,
* SnoozeHire's own alerts and digests (``[SnoozeHire]`` in the subject), which land in
  the member's inbox and would otherwise be alerted again on every tick.

Everything else gets a weak verdict that the tool-less classifier run may override.
Every verdict also says whether the mail is **bulk** (:func:`is_bulk_mail`): the
monitor drops bulk mail that is about none of the member's applications unless it is
an offer, interview, assessment or a recruiter writing.
The rules are generic: no names, addresses or companies from anyone's job search.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from snoozehire.contracts.connectors import MailMessage, MessageClass, is_own_notice

from .filters import ATS_SENDER_DOMAINS, is_linkedin
from .otp import extract_code, extract_link, has_verification_link, looks_like_otp_mail
from .parse import address_domain, domain_matches

__all__ = [
    "HEAD_CHARS",
    "HIGH_RECALL_CLASSES",
    "RuleVerdict",
    "classify_by_rules",
    "from_ats_or_linkedin",
    "is_bulk_mail",
    "message_head",
]

HEAD_CHARS = 900
"""How much of the body the rules read (subject + first 900 characters)."""

HIGH_RECALL_CLASSES: frozenset[MessageClass] = frozenset(
    {MessageClass.OFFER, MessageClass.INTERVIEW, MessageClass.ASSESSMENT}
)
"""Classes whose recall must stay at least 98% (QA3); rules win ties for these."""


@dataclass(frozen=True, slots=True)
class RuleVerdict:
    """The outcome of the rules for one message."""

    classification: MessageClass
    confidence: float
    decisive: bool
    rule: str
    noise: bool = False
    """Not about the member's applications: never stored as an inbox event."""
    bulk: bool = False
    """Bulk mail from a sender that is neither an ATS nor LinkedIn (:func:`is_bulk_mail`)."""


def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


_OFFER = _rx(
    r"offer letter|pleased to (extend|offer)|(excited|happy|delighted|thrilled) to "
    r"(extend|offer) you|we('| a)re (excited|happy|delighted|pleased) to offer|"
    r"formal offer|offer of employment|your (job )?offer (from|letter|details|package)"
)
_REJECTION = _rx(
    r"decided (not )?to (move|proceed|pursue|go) (forward )?with (other|another)|"
    r"regret to inform|not (be )?moving (forward|ahead)|won'?t be moving (forward|ahead)|"
    r"moved? forward with (other|another)|will not be (progressing|moving|proceeding)|"
    r"not been selected|no longer (being )?considered|position has (now )?been filled|"
    r"decided not to (proceed|move forward|move ahead|progress|pursue|continue)|"
    r"pursue other candidates|other candidates whose|unable to offer you"
)
"""Unambiguous rejection phrases: decisive."""
_REJECTION_WEAK = _rx(
    r"we have decided|decided not to|unfortunately,? (we|after|at this time|the (position|role))"
)
"""Phrases that often but not always mean a rejection ("we have decided to move you
forward"): a weak verdict below the terminal-move bar, never decisive."""
_ASSESSMENT = _rx(
    r"online assessment|coding (test|challenge|assessment|round|exercise)|hackerrank|codility|"
    r"codesignal|hackerearth|mettl|testgorilla|coderbyte|codingame|imocha|\bkarat\b|"
    r"take[- ]?home (assignment|test|exercise|challenge|task)|technical assessment|"
    r"assessment (stage|invite|invitation|link)|complete (the|an|this|your) assessment"
)
_INTERVIEW = _rx(
    r"invite you (to|for) (an? )?(interview|call|chat|conversation|discussion)|"
    r"schedule (an|your|a|the) (interview|call|chat)|interview (invitation|invite|schedule|slot|request)s?\b|"
    r"next round|you('ve| have) been shortlisted|share your availability|calendly\.com|"
    r"book a (time|slot)|would (like|love) to (speak|chat|connect|talk) with you|"
    r"invitation to interview|phone screen|technical interview|onsite interview|"
    r"interview with (us|the team)|availability for (an|a) (interview|call)|"
    r"(move|moving|moved|advance|advancing) (you )?(forward )?to the (next|interview|final|onsite) "
    r"(stage|round)|interview stage"
)
_ACTION = _rx(
    r"confirm your identity|verify your identity|problem with your|a task awaits|"
    r"complete (your |the |this )?(application|questionnaire|profile|form)|action required|"
    r"incomplete application|finish your application|additional information (is )?(needed|required)"
)
_VIEWED = _rx(r"application was viewed|viewed your application|your application has been viewed")
_RECEIVED = _rx(
    r"application was sent|thank(s| you)( so much)? for (your )?(appl|interest|submitting)|"
    r"received your application|application (is in|received|submitted|has been received)|"
    r"thanks for applying|keep track of your application|thanks for wanting|under review|"
    r"we('ve| have) received|successfully (submitted|applied)"
)
_BOUNCE_SUBJECT = _rx(
    r"delivery status notification|undeliverable|undelivered mail|mail delivery (failed|subsystem)|"
    r"returned mail|delivery (has )?failed|failure notice"
)
_BOUNCE_SENDER = _rx(r"^(mailer-daemon|postmaster)@")
_AUTO_REPLY_SUBJECT = _rx(
    r"out of (the )?office|automatic reply|auto(matic)?[- ]?reply|autoreply|on (annual )?leave"
)
_OPT_OUT = _rx(
    r"\bunsubscribe me\b|remove me from|stop (emailing|contacting) me|do not (contact|email) me|"
    r"please don'?t (contact|email) me|not interested,? (please|thanks)"
)
_JOB_ALERT = _rx(
    r"jobs? (in|for) you|recommended (jobs|roles)|new jobs? (matching|for)|job alert|"
    r"\bis hiring\b|jobs you may be interested|top jobs|similar jobs|hottest .* jobs|"
    r"see who else (applied|is applying)|applied by your peers"
)
_JOB_ALERT_SENDER = _rx(r"^(jobalerts?|job-alerts?|jobs-listings|alerts?)[-._]?(noreply)?@")
_NOISE = _rx(
    r"newsletter|webinar|\bcourse\b|bootcamp|% off|\bsale\b|\bdeal(s)?\b|discount|"
    r"referral request|requesting (a )?referral|campus placements?|black friday|"
    r"your (order|receipt|invoice|statement)|subscription"
)
_PROMO = _rx(
    r"save up to|\bsave (₹|\$|€|£|rs\.?) ?\d|\d ?% off\b|cash ?back|coupon|"
    r"promo(tion(al)?)? code|voucher|limited[- ]time|free trial|flash sale|"
    r"(special|exclusive) (offer|deal)|black friday|cyber monday"
)
"""Shop and app-store promotions, read in the subject only. Checked before the decision
rules, since their subjects borrow job words ("your offer from ...")."""
_ACCOUNT_NOTICE = _rx(
    r"new (device|sign[- ]?in|log[- ]?in)|verify (your|this) device|"
    r"(sign[- ]?in|log[- ]?in) (attempt|alert)|unusual (activity|sign[- ]?in|log[- ]?in)|"
    r"password (was |has been )?(successfully )?(reset|changed|updated)|"
    r"reset (your )?password|password reset|forgot (your )?password|"
    r"recover (your )?account|account recovery|security alert|was this you"
)
"""Account-security notices, read in the subject only: a body can carry "forgot your
password?" in the footer of real application mail."""
_BULK_PRECEDENCE = frozenset({"bulk", "list", "junk"})
_RECRUITER = _rx(
    r"\brole\b|position|opportunit|interview|candidate|hiring|\bjob\b|recruit|"
    r"your (profile|background|experience)|new message|inmail|sent you a message"
)
_VERIFY_MAIL = _rx(
    r"verify your (email|e-mail|account|address)|confirm your (email|e-mail|account|address)|"
    r"activate your account|email verification|magic link|sign[- ]in link|login link|"
    r"verification link"
)
_AUTOMATED_SENDER = _rx(
    r"no-?reply|do-?not-?reply|notification|mailer|news|marketing|^info@|^hello@"
)


def message_head(message: MailMessage) -> str:
    """Subject plus the start of the body, lower-cased: what the rules read."""
    return f"{message.subject}\n{message.text[:HEAD_CHARS]}".lower()


def from_ats_or_linkedin(message: MailMessage) -> bool:
    """True when an ATS or LinkedIn sent ``message`` (mail on a company's behalf)."""
    domain = address_domain(message.from_address)
    return is_linkedin(domain) or any(domain_matches(domain, d) for d in ATS_SENDER_DOMAINS)


def is_bulk_mail(message: MailMessage) -> bool:
    """True for mail sent in bulk (a ``List-Unsubscribe`` header or ``Precedence:
    bulk``) by a sender that is neither an ATS nor LinkedIn, whose application mail
    carries the same headers. Marketing, courses and newsletters look like this; a
    recruiter or hiring team writing to the member does not."""
    if from_ats_or_linkedin(message):
        return False
    precedence = message.headers.get("Precedence", "").strip().lower()
    return "List-Unsubscribe" in message.headers or precedence in _BULK_PRECEDENCE


def _auto_replied(message: MailMessage) -> bool:
    auto = message.headers.get("Auto-Submitted", "").lower()
    if auto.startswith("auto-replied"):
        return True
    if "X-Autoreply" in message.headers or "X-Autorespond" in message.headers:
        return True
    return bool(_AUTO_REPLY_SUBJECT.search(message.subject))


def _is_otp(message: MailMessage) -> bool:
    if _VERIFY_MAIL.search(message_head(message)) and has_verification_link(message):
        return True  # a magic link or email-verification link (B4)
    if not looks_like_otp_mail(message.subject, message.text):
        return False
    domain = address_domain(message.from_address)
    return extract_code(message) is not None or extract_link(message, [domain]) is not None


def _decisive(
    cls: MessageClass, confidence: float, rule: str, *, noise: bool = False
) -> RuleVerdict:
    return RuleVerdict(cls, confidence, decisive=True, rule=rule, noise=noise)


def _system_verdict(message: MailMessage) -> RuleVerdict | None:
    sender = message.from_address.lower()
    if _BOUNCE_SENDER.search(sender) or _BOUNCE_SUBJECT.search(message.subject):
        return _decisive(MessageClass.BOUNCE, 0.95, "bounce")
    if _auto_replied(message):
        return _decisive(MessageClass.AUTO_REPLY, 0.9, "auto_reply")
    return None


_DECISION_RULES: tuple[tuple[MessageClass, re.Pattern[str], float], ...] = (
    (MessageClass.REJECTION, _REJECTION, 0.9),
    (MessageClass.OFFER, _OFFER, 0.95),
    (MessageClass.ASSESSMENT, _ASSESSMENT, 0.9),
    (MessageClass.INTERVIEW, _INTERVIEW, 0.85),
)
_STATUS_RULES: tuple[tuple[MessageClass, re.Pattern[str], float], ...] = (
    (MessageClass.ACTION_NEEDED, _ACTION, 0.85),
    (MessageClass.APPLICATION_VIEWED, _VIEWED, 0.95),
    (MessageClass.ACKNOWLEDGEMENT, _RECEIVED, 0.85),
)


def _fallback(message: MailMessage) -> RuleVerdict:
    sender = message.from_address.lower()
    domain = address_domain(sender)
    head = message_head(message)
    from_ats = any(domain_matches(domain, d) for d in ATS_SENDER_DOMAINS)
    if is_linkedin(domain) and _RECRUITER.search(head):
        return RuleVerdict(
            MessageClass.RECRUITER_MESSAGE, 0.55, decisive=False, rule="linkedin_message"
        )
    if from_ats:
        return RuleVerdict(MessageClass.ACKNOWLEDGEMENT, 0.5, decisive=False, rule="ats_sender")
    if not _AUTOMATED_SENDER.search(sender) and _RECRUITER.search(head):
        return RuleVerdict(
            MessageClass.RECRUITER_MESSAGE, 0.6, decisive=False, rule="person_job_words"
        )
    return RuleVerdict(MessageClass.OTHER, 0.3, decisive=False, rule="none")


def classify_by_rules(message: MailMessage) -> RuleVerdict:
    """Classify one message by rules (first match wins). Untrusted text is only matched
    against fixed patterns; nothing in it is executed or followed (S3)."""
    verdict = _classify(message)
    if not verdict.noise and is_bulk_mail(message):
        return replace(verdict, bulk=True)
    return verdict


def _classify(message: MailMessage) -> RuleVerdict:
    if is_own_notice(message.subject):
        # SnoozeHire's own alert or digest in the member's inbox: reading it back as job
        # mail would alert it again, every tick.
        return _decisive(MessageClass.OTHER, 1.0, "own_notice", noise=True)
    system = _system_verdict(message)
    if system is not None:
        return system
    if _PROMO.search(message.subject):
        # Before the decision rules: "your offer from <store>" is not a job offer.
        return _decisive(MessageClass.OTHER, 0.85, "promotion", noise=True)
    head = message_head(message)
    for cls, pattern, confidence in _DECISION_RULES:
        if pattern.search(head):
            return _decisive(cls, confidence, cls.value)
    if _is_otp(message):
        return _decisive(MessageClass.OTP, 0.95, "otp", noise=True)
    if _ACCOUNT_NOTICE.search(message.subject):
        return _decisive(MessageClass.OTHER, 0.85, "account_notice", noise=True)
    if _OPT_OUT.search(head):
        return _decisive(MessageClass.OPT_OUT, 0.85, "opt_out")
    for cls, pattern, confidence in _STATUS_RULES:
        if pattern.search(head):
            return _decisive(cls, confidence, cls.value)
    if _JOB_ALERT_SENDER.search(message.from_address.lower()) or _JOB_ALERT.search(head):
        return _decisive(MessageClass.JOB_ALERT, 0.9, "job_alert", noise=True)
    if _NOISE.search(message.subject):
        return _decisive(MessageClass.OTHER, 0.8, "noise", noise=True)
    if _REJECTION_WEAK.search(head):
        return RuleVerdict(MessageClass.REJECTION, 0.7, decisive=False, rule="rejection_weak")
    return _fallback(message)
