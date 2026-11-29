"""Deterministic ATS scorer (C4, BF18).

Owned by the resume module (docs/build/BUILD_BRIEF.md section 4).

* :class:`DeterministicAtsScorer` implements the ``Scorer`` contract: keyword, skill,
  title, section and date components, ``missing_in_master`` (BF18) and ``genuine_gaps``
  (C7). Pure code, no model, no network.
* :mod:`.terms` holds the shared normalisation, synonym table and skill vocabulary.
"""

from .ats import DEFAULT_WEIGHTS, SCORER_VERSION, DeterministicAtsScorer
from .terms import Vocabulary, canonical_skill, contains_term, find_terms, fold

__all__ = [
    "DEFAULT_WEIGHTS",
    "SCORER_VERSION",
    "DeterministicAtsScorer",
    "Vocabulary",
    "canonical_skill",
    "contains_term",
    "find_terms",
    "fold",
]
