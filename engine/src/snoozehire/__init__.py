"""SnoozeHire engine package.

Get hired while you snooze: code enforces the rules, Claude does the judgment, each job
gets a fresh context, and every side effect goes through the engine (ADR-0001).
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__: str = version("snoozehire")
except PackageNotFoundError:  # pragma: no cover - only when running from a bare checkout
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
