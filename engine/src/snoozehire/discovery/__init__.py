"""Source registry and sources: LinkedIn search, JobSpy, job-alert mail, ATS board APIs, dedup (A1, A2, X1, X8, BF16, BF20-BF22, ON10).

Owned by the discovery module (docs/build/BUILD_BRIEF.md section 4).

* :mod:`.registry`: :class:`SourceRegistry` (X1, X5) and the ``JdEnricher`` protocol.
* :mod:`.sources`: LinkedIn search (S1-budgeted), JobSpy boards, job-alert mail, ATS APIs.
* :mod:`.dedup`, :mod:`.normalize`: cross-source identity (X8).
* :mod:`.observations`: ghost and repost observations (BF20).
* :mod:`.pages`: saved searches -> queries and the page suggestion (A2, LOC6).
* :mod:`.history_import`: prior application history (ON10).
* :mod:`.runner`: one discovery run (sources -> dedup -> store -> screening).
* :mod:`.factory`: a member's registry, gated by their config.

JobSpy and Playwright are imported lazily, only on the live paths.
"""

from .registry import JdEnricher, SourceRegistry
from .runner import DiscoveryReport, DiscoveryRunner

__all__ = ["DiscoveryReport", "DiscoveryRunner", "JdEnricher", "SourceRegistry"]
