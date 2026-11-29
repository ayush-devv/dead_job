"""The composition root: wires every module into one engine (BUILD_BRIEF section 5).

* :func:`build_engine` / :class:`Engine`: store, policy, resume, browser, mail and the
  spine's job workflow and MCP tool registry.
* :mod:`snoozehire.app.console`: the console's dependency factory (console <-> store).

Owned by the integrator.
"""

from .answers import AnswerProviders, StoredAnswerProvider
from .engine import Engine, EngineSettings, MailFactory, build_engine, playbook_for
from .outreach import MemberSendEmail
from .sessions import BrowserSessionFactory, RunSessionProvider, SessionServices

__all__ = [
    "AnswerProviders",
    "BrowserSessionFactory",
    "Engine",
    "EngineSettings",
    "MailFactory",
    "MemberSendEmail",
    "RunSessionProvider",
    "SessionServices",
    "StoredAnswerProvider",
    "build_engine",
    "playbook_for",
]
