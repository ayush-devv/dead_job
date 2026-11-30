"""Live checks against a real Gmail account and a real model (skipped by default).

Run by hand with ``uv run pytest engine/tests/mail -m live`` and, for the mailbox:

* ``SNOOZEHIRE_LIVE_GMAIL_ADDRESS``: a test Gmail address with 2-Step Verification,
* ``SNOOZEHIRE_LIVE_GMAIL_APP_PASSWORD``: its app password.

For the model eval (QA3) also set ``SNOOZEHIRE_LIVE_DRIVER=1`` and
``SNOOZEHIRE_LIVE_CLAUDE_TOKEN`` (a ``claude setup-token`` token; the real
``ClaudeCodeDriver`` from :func:`snoozehire.driver.live_driver_for_tests`). These tests
only read; they never send mail.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.connectors import MailFilter, SecretRef
from snoozehire.contracts.driver import BrainDriver
from snoozehire.driver import live_driver_for_tests
from snoozehire.mail.classifier import MailClassifier
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.eval import evaluate, load_samples, passes_qa3
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.settings import MailServerSettings
from tests.contracts.fakes import InMemoryPolicy
from tests.mail.fakes import MemorySecretStore

pytestmark = pytest.mark.live

EVAL_SET = (
    Path(__file__).resolve().parents[1] / "fixtures" / "mail" / "eval" / "job_mail_eval.jsonl"
)


def _live_connector() -> ImapSmtpConnector:
    address = os.environ.get("SNOOZEHIRE_LIVE_GMAIL_ADDRESS")
    password = os.environ.get("SNOOZEHIRE_LIVE_GMAIL_APP_PASSWORD")
    if not address or not password:
        pytest.skip("set SNOOZEHIRE_LIVE_GMAIL_ADDRESS and SNOOZEHIRE_LIVE_GMAIL_APP_PASSWORD")
    ref = SecretRef(member_id="live", name="mail/app_password")
    return ImapSmtpConnector(
        "live",
        MailServerSettings(address=address),
        MemorySecretStore({ref.uri: password}),
        PolicyOtpGate(InMemoryPolicy()),
    )


async def test_live_gmail_health() -> None:
    health = await _live_connector().health()
    assert health.ok, health.detail


async def test_live_gmail_fetch_is_read_only() -> None:
    connector = _live_connector()
    messages = await connector.fetch_job_mail(
        MailFilter(
            since=utc_now() - timedelta(days=1), subject_keywords=["application"], max_messages=5
        )
    )
    assert all(m.received_at >= utc_now() - timedelta(days=2) for m in messages)


async def test_live_model_classifier_meets_qa3(tmp_path: Path) -> None:
    if os.environ.get("SNOOZEHIRE_LIVE_DRIVER") != "1":
        pytest.skip("set SNOOZEHIRE_LIVE_DRIVER=1 to run the model eval")
    try:
        driver = live_driver_for_tests(tmp_path)  # needs SNOOZEHIRE_LIVE_CLAUDE_TOKEN
    except LookupError as exc:
        pytest.skip(str(exc))
    assert isinstance(driver, BrainDriver)
    report = await evaluate(MailClassifier(driver), load_samples(EVAL_SET))
    assert passes_qa3(report), report.misses
