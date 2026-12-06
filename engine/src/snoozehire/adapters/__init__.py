"""Tier-1 portal adapters with offline fixtures (A3-A7, B1, B2, X2, X4, X6; realises
ADR-0011's ``adapters/`` folder).

Owned by the browser module (docs/build/BUILD_BRIEF.md section 4). Every adapter
implements :class:`~snoozehire.contracts.adapters.ApplyAdapter` (contract
:data:`~snoozehire.contracts.adapters.CONTRACT_VERSION`) and only ever drives the gated
:class:`~snoozehire.contracts.adapters.ApplySession`.

:func:`select_adapter` picks the best adapter for a URL (B1); :func:`run_apply` runs one.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.adapters import ApplyAdapter

from .ashby import AshbyAdapter
from .base import BaseFormAdapter, MultiStepAdapter, ScriptedAdapter, ScriptStep
from .greenhouse import GreenhouseAdapter
from .lever import LeverAdapter
from .linkedin_easy_apply import LinkedInEasyApplyAdapter
from .naukri import NaukriAdapter
from .runner import run_apply
from .short_link import ShortLinkAdapter
from .testbed import LocalTestbedAdapter
from .workday import WorkdayAdapter

__all__ = [
    "AshbyAdapter",
    "BaseFormAdapter",
    "GreenhouseAdapter",
    "LeverAdapter",
    "LinkedInEasyApplyAdapter",
    "LocalTestbedAdapter",
    "MultiStepAdapter",
    "NaukriAdapter",
    "ScriptStep",
    "ScriptedAdapter",
    "ShortLinkAdapter",
    "WorkdayAdapter",
    "default_adapters",
    "run_apply",
    "select_adapter",
]

_MIN_CONFIDENCE = 0.5


def default_adapters(
    naukri_enabled: Callable[[MemberId], bool] | None = None,
) -> list[ApplyAdapter]:
    """One instance of every shipped tier-1 adapter. ``naukri_enabled`` reads each
    member's ``naukri.enabled`` (None: on, for tests and embedding)."""
    return [
        LocalTestbedAdapter(),
        LinkedInEasyApplyAdapter(),
        GreenhouseAdapter(),
        LeverAdapter(),
        WorkdayAdapter(),
        AshbyAdapter(),
        NaukriAdapter(naukri_enabled),
        ShortLinkAdapter(),
    ]


def select_adapter(
    url: str, html: str | None = None, adapters: Sequence[ApplyAdapter] | None = None
) -> ApplyAdapter | None:
    """The adapter most confident about ``url`` (B1), or None for an unknown portal (B2)."""
    best: ApplyAdapter | None = None
    best_score = _MIN_CONFIDENCE
    for adapter in adapters if adapters is not None else default_adapters():
        score = adapter.detect(url, html)
        if score >= best_score and (best is None or score > best_score):
            best, best_score = adapter, score
    return best
