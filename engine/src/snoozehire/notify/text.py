"""Small text helpers shared by the notifiers."""

from __future__ import annotations

import re

__all__ = ["one_line"]

_SPACE = re.compile(r"\s+")


def one_line(text: str, limit: int) -> str:
    """Collapse all whitespace (newlines, tabs, runs of spaces) to single spaces and cut
    to ``limit`` characters with an ellipsis.

    WhatsApp template parameters reject newlines, tabs and long runs of spaces, and mail
    subjects must not carry header-breaking newlines, so every notifier uses this.
    """
    if limit < 1:
        msg = "limit must be at least 1"
        raise ValueError(msg)
    flat = _SPACE.sub(" ", text).strip()
    if len(flat) <= limit:
        return flat
    return flat[: max(limit - 1, 0)].rstrip() + "…"
