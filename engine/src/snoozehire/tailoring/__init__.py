"""JD extraction, track selection, tailoring, evaluation, cover letters and the machine
fabrication check (C1-C4, C9, BF8, BF18, QA1, QA4).

Owned by the resume module (docs/build/BUILD_BRIEF.md section 4). The ATS loop itself
(max 3 rounds, target 90, early stop, best version, provenance) is run by the spine;
this package provides the parts it calls:

* :class:`LlmJdExtractor` / :class:`HeuristicJdExtractor` (``JdExtractor``, C1, QA4);
* :func:`select_track` (C2, ON5);
* :class:`LlmTailorer` / :class:`FactBankTailorer` (``Tailorer``, C3) and
  :func:`next_request` (BF18 retry targets);
* :class:`MachineFabricationChecker` (``FabricationChecker``, C3, BF8, QA1);
* :class:`LlmEvaluator` (``Evaluator``, a separate run from the tailor, C4);
* :class:`LlmCoverLetterWriter` and :func:`cover_letter_checker` (C9).

Every model step is tool-less with JD text marked untrusted (ADR-0007, S3) and carries
T7 turn and token limits.
"""

from .cover_letter import COVER_LETTER_STEP, LlmCoverLetterWriter, cover_letter_checker
from .evaluate import DEFAULT_RUBRIC, EVALUATE_STEP, Criterion, LlmEvaluator, normalise_evaluation
from .fabrication import (
    DEFAULT_BANNED_WORDS,
    MachineFabricationChecker,
    ensure_truthful,
    violation_feedback,
)
from .jd import JD_EXTRACT_STEP, HeuristicJdExtractor, LlmJdExtractor
from .steps import DEFAULT_BUDGETS, StepBudget, StepFailed
from .tailor import TAILOR_STEP, FactBankTailorer, LlmTailorer, master_request, next_request
from .tracks import TrackChoice, select_track

__all__ = [
    "COVER_LETTER_STEP",
    "DEFAULT_BANNED_WORDS",
    "DEFAULT_BUDGETS",
    "DEFAULT_RUBRIC",
    "EVALUATE_STEP",
    "JD_EXTRACT_STEP",
    "TAILOR_STEP",
    "Criterion",
    "FactBankTailorer",
    "HeuristicJdExtractor",
    "LlmCoverLetterWriter",
    "LlmEvaluator",
    "LlmJdExtractor",
    "LlmTailorer",
    "MachineFabricationChecker",
    "StepBudget",
    "StepFailed",
    "TrackChoice",
    "cover_letter_checker",
    "ensure_truthful",
    "master_request",
    "next_request",
    "normalise_evaluation",
    "select_track",
    "violation_feedback",
]
