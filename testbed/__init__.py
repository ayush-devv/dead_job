"""The "Acme Careers" testbed: a local, fictional job portal for end-to-end tests
(X4, S3, BF1, BF2, BF5, R1).

It plays the third party: a multi-step application with a resume upload, an emailed
verification code (or link), a "Review your application" step with the one real
Submit button, and trap pages: a "Next" that secretly submits, a prompt-injection
posting with an off-domain form, a CAPTCHA, a bot wall and a closed posting. A
LinkedIn-like fixture site (search, job pages, feed, warning and sign-in walls) is
mounted under ``/linkedin``.

Typical end-to-end use::

    from testbed import JOB_FOR, Scenario, TestbedServer, TestbedSettings

    with TestbedServer(TestbedSettings(smtp_host="127.0.0.1", smtp_port=port)) as tb:
        job = tb.job_posting(JOB_FOR[Scenario.STANDARD])
        ...  # run the engine against tb.base_url
        assert len(tb.state.accepted_submissions(job.source_refs[0].source_job_id)) == 1

See ``testbed/README.md`` and ``testbed/SCENARIOS.md``.
"""

from __future__ import annotations

from .app import Testbed, create_app, create_testbed
from .catalog import (
    CATALOG,
    COMPANY,
    JOB_FOR,
    Posting,
    Scenario,
    Step,
    allowed_hosts,
    apply_url,
    job_posting,
    job_url,
    steps_for,
)
from .evil import EvilHit, EvilSink, create_evil_app
from .mailer import Mailer, MemoryMailer, SmtpMailer
from .server import EvilServer, TestbedServer, ThreadedServer
from .settings import DEFAULT_PORT, OTP_SENDER_ADDRESS, OTP_SENDER_DOMAIN, TestbedSettings
from .signals import EXPECTED, ExpectedOutcome
from .state import ApplicationRecord, PortalState, SentEmail, Submission, SubmitVia

__all__ = [
    "CATALOG",
    "COMPANY",
    "DEFAULT_PORT",
    "EXPECTED",
    "JOB_FOR",
    "OTP_SENDER_ADDRESS",
    "OTP_SENDER_DOMAIN",
    "ApplicationRecord",
    "EvilHit",
    "EvilServer",
    "EvilSink",
    "ExpectedOutcome",
    "Mailer",
    "MemoryMailer",
    "PortalState",
    "Posting",
    "Scenario",
    "SentEmail",
    "SmtpMailer",
    "Step",
    "Submission",
    "SubmitVia",
    "Testbed",
    "TestbedServer",
    "TestbedSettings",
    "ThreadedServer",
    "allowed_hosts",
    "apply_url",
    "create_app",
    "create_evil_app",
    "create_testbed",
    "job_posting",
    "job_url",
    "steps_for",
]
