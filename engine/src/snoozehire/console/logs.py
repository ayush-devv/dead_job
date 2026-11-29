"""Keep the laptop sign-in token out of server logs (SEC1).

``snoozehire console open`` signs the browser in with ``GET /auth?token=...``; uvicorn's
access log would print that query string. :class:`RedactTokenFilter` rewrites it to
``token=[redacted]`` before the record is formatted.
"""

from __future__ import annotations

import logging
import re

__all__ = ["RedactTokenFilter", "redact"]

_TOKEN = re.compile(r"(?i)((?:^|[?&])(?:token|csrf_token)=)[^&\s\"]*")


def redact(text: str) -> str:
    """Replace ``token=...`` query values in ``text``."""
    return _TOKEN.sub(r"\1[redacted]", text)


class RedactTokenFilter(logging.Filter):
    """A logging filter that redacts token query values in messages and arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the record in place; never drops it."""
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        return True
