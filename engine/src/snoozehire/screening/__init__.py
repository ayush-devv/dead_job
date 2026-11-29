"""Screening rules: role, level, years, stack, work authorization, location, salary, blocklist, cooldown (A4, A8, LOC1-LOC7, BF13-BF17).

Owned by the discovery module (docs/build/BUILD_BRIEF.md section 4). Everything here is
deterministic code: no model, no network, no I/O beyond reading the shipped data tables.

* :class:`~.screener.Screener`: runs every rule and returns a ``ScreeningDecision``.
* :mod:`.locations`: alias table, parsing and LOC1-LOC6 matching.
* :mod:`.language`: JD language and spoken-language demands (LOC7).
* :mod:`.roles`, :mod:`.skills`, :mod:`.salary`, :mod:`.authorization`, :mod:`.rules`,
  :mod:`.history`: the individual rules (A4, A8, BF13-BF17).
"""

from .history import ApplicationHistory
from .locations import LocationResolver
from .screener import PrescreenVerdict, Screener

__all__ = ["ApplicationHistory", "LocationResolver", "PrescreenVerdict", "Screener"]
