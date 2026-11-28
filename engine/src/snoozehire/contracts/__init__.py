"""Shared contracts: pydantic models and ``typing.Protocol`` interfaces between modules.

Owned by the Foundation agent and read-only for module builders (BUILD_BRIEF rule 1);
request changes through ``contractChangeRequests``. Import from the submodules:

* :mod:`.jobs`: JobPosting, Opportunity, LifecycleState (E2), IdentityKey (X8),
  ParkInfo, ScreeningDecision, OpportunityStore.
* :mod:`.adapters`: SourceAdapter, ApplyAdapter, ApplySession, ApplyOutcome (X1, X2).
* :mod:`.connectors`: MailConnector, Notifier, SheetSync, SecretStore (X3, SEC1).
* :mod:`.driver`: BrainDriver, StepSpec, StepResult, FakeDriver (ADR-0001).
* :mod:`.resume`: FactBank, Tailorer, Scorer, Evaluator, ScoreReport (C1-C10).
* :mod:`.tools`: MCP tool names, input/output models, job tokens (ADR-0003, ADR-0005).
* :mod:`.policy`: PolicyService, BudgetKind, IdempotencyKey, KillSwitch (S1, S6, T7, H7).
* :mod:`.config`: SnoozeHireConfig (G1) incl. caps, run windows, locations, autonomy.
* :mod:`.errors`: Parked, Blocked, BudgetExceeded, GateRefused, ...
"""

from .adapters import CONTRACT_VERSION

__all__ = ["CONTRACT_VERSION"]
