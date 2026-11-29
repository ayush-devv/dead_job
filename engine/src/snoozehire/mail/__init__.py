"""IMAP/SMTP connector, scoped OTP fetch, job-mail monitor, classifier (M1, M3, M4, B4, BF4, E2, E3, E5, ADR-0006).

Owned by the mail module (docs/build/BUILD_BRIEF.md section 4).

* :class:`ImapSmtpConnector`: the :class:`~snoozehire.contracts.connectors.MailConnector`
  for Gmail with an app password. OTP reads are gated by :class:`PolicyOtpGate`.
* :class:`OtpHandoff`: fetch an OTP and type it through an :class:`OtpSink` (the model
  never sees it).
* :class:`JobMailMonitor`: job mail -> :class:`~snoozehire.contracts.connectors.InboxEvent`
  -> lifecycle moves, with :class:`MailClassifier` (rules + a tool-less model step).
"""

from .classifier import CLASSIFY_STEP_NAME, MailClassifier, classify_step_spec
from .connector import CONNECTOR_NAME, ImapSmtpConnector, send_outcome
from .gates import OtpReadGate, PolicyOtpGate
from .handoff import OtpHandoff, OtpSink, build_otp_request
from .lifecycle import LifecycleRules, mark_ghosted
from .monitor import InboxEventSink, InMemoryInboxEventSink, JobMailMonitor, MonitorReport
from .otp import OtpReadSchedule, otp_sender_domains
from .rules import classify_by_rules
from .sent_log import InMemorySentLog, JsonlSentLog, SentLog
from .settings import MailServerSettings, TransportSecurity

__all__ = [
    "CLASSIFY_STEP_NAME",
    "CONNECTOR_NAME",
    "ImapSmtpConnector",
    "InMemoryInboxEventSink",
    "InMemorySentLog",
    "InboxEventSink",
    "JobMailMonitor",
    "JsonlSentLog",
    "LifecycleRules",
    "MailClassifier",
    "MailServerSettings",
    "MonitorReport",
    "OtpHandoff",
    "OtpReadGate",
    "OtpReadSchedule",
    "OtpSink",
    "PolicyOtpGate",
    "SentLog",
    "TransportSecurity",
    "build_otp_request",
    "classify_by_rules",
    "classify_step_spec",
    "mark_ghosted",
    "otp_sender_domains",
    "send_outcome",
]
