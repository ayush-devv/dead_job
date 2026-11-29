"""CDP browser control, tier-2 observe/act/extract, submit gate, BF2 backstop, evidence
(ADR-0005, R1, B1-B6, BF1-BF5, S1, S7, X6).

Owned by the browser module (docs/build/BUILD_BRIEF.md section 4). Entry points:

* :class:`~snoozehire.browser.runtime.BrowserRuntime`: CDP attach / persistent profile.
* :class:`~snoozehire.browser.session.GatedSession`: the gated ``ApplySession``.
* :func:`~snoozehire.browser.tools.register_browser_tools`: MCP tool handlers.
* :func:`~snoozehire.browser.posting.check_posting_open`: BF1.
* :class:`~snoozehire.browser.linkedin.LinkedInMeter`: the shared LinkedIn budget (S1).
* :class:`~snoozehire.browser.learning.ProposalWriter`: X6 proposals.
"""

from .confirm import Confirmation, detect_confirmation
from .evidence import EvidenceStore, TraceEntry, mask_secrets, prune_evidence
from .hosts import KNOWN_ATS_HOSTS, HostPin, LiveSitesDisabled, pins_for_job
from .learning import ProposalWriter
from .linkedin import LinkedInBudgetExhausted, LinkedInMeter, is_linkedin_host
from .posting import PostingCheck, PostingStatus, check_posting_open
from .runtime import BrowserRuntime, validate_cdp_url
from .services import (
    AccountLookup,
    ApplyEvents,
    AtsGate,
    ProvenanceAtsGate,
    StoreApplyEvents,
    VaultAccountService,
)
from .session import GatedSession, SessionDeps
from .settings import BrowserMode, BrowserSettings
from .tools import SessionProvider, register_browser_tools
from .walls import WallKind, detect_wall

__all__ = [
    "KNOWN_ATS_HOSTS",
    "AccountLookup",
    "ApplyEvents",
    "AtsGate",
    "BrowserMode",
    "BrowserRuntime",
    "BrowserSettings",
    "Confirmation",
    "EvidenceStore",
    "GatedSession",
    "HostPin",
    "LinkedInBudgetExhausted",
    "LinkedInMeter",
    "LiveSitesDisabled",
    "PostingCheck",
    "PostingStatus",
    "ProposalWriter",
    "ProvenanceAtsGate",
    "SessionDeps",
    "SessionProvider",
    "StoreApplyEvents",
    "TraceEntry",
    "VaultAccountService",
    "WallKind",
    "check_posting_open",
    "detect_confirmation",
    "detect_wall",
    "is_linkedin_host",
    "mask_secrets",
    "pins_for_job",
    "prune_evidence",
    "register_browser_tools",
    "validate_cdp_url",
]
