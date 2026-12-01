"""Codes a site sends to the member's phone by text message (B4, SEC1).

* :mod:`.codes`: which text is the site's and the code in it (pure functions).
* :mod:`.messages`: texts forwarded from an iPhone into this Mac's Messages app.
* :mod:`.forwarded`: texts an Android forwarder app sends to the member's mailbox.
* :mod:`.source`: :class:`TextCodes`, which waits for the code and hands it to the engine.

The code goes from the reader to the browser field as a secret; a model never sees a
text, its sender or its code, and none is logged.
"""

from __future__ import annotations

from .codes import TextMessage, code_in, names_site, pick_code, site_words
from .source import TextCodeRequest, TextCodeResult, TextCodes, TextReader, TextsUnavailable

__all__ = [
    "TextCodeRequest",
    "TextCodeResult",
    "TextCodes",
    "TextMessage",
    "TextReader",
    "TextsUnavailable",
    "code_in",
    "names_site",
    "pick_code",
    "site_words",
]
