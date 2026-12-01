"""Wait for the code a site sent by text message and hand it to the engine (B4, SEC1).

:class:`TextCodes` reads the member's text readers (:mod:`.messages`, :mod:`.forwarded`)
on their own intervals until the code arrives or the code window closes, checking that
the run may go on (kill switch, pause: H7) before every read. The code comes back as a
:class:`~pydantic.SecretStr` for the browser field; nothing here logs a text or a code.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from .codes import TextMessage, pick_code

__all__ = ["TextCodeRequest", "TextCodeResult", "TextCodes", "TextReader", "TextsUnavailable"]

_log = logging.getLogger(__name__)

_SLACK = timedelta(seconds=30)
"""How long before the request a text may have arrived (the site may be quick)."""


class TextsUnavailable(Exception):
    """A reader cannot read texts here (no permission, not set up); ``detail`` says why."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@runtime_checkable
class TextReader(Protocol):
    """One place the member's texts can be read on this machine."""

    @property
    def name(self) -> str:
        """Short name for reports ("Messages on this Mac")."""
        ...

    @property
    def poll_seconds(self) -> float:
        """How often to read while waiting for a code."""
        ...

    async def texts_since(self, since: datetime) -> list[TextMessage]:
        """Texts received at or after ``since``; raises :class:`TextsUnavailable`."""
        ...


@dataclass(frozen=True, slots=True)
class TextCodeRequest:
    """One wait for a code: when the form asked, until when, and the site's names."""

    requested_at: datetime
    deadline: datetime
    site_words: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TextCodeResult:
    """What the wait found. ``code`` is a secret for the browser field only."""

    code: SecretStr | None = None
    reads: int = 0
    unavailable: tuple[str, ...] = field(default_factory=tuple[str, ...])
    """Why readers could not read (no permission, ...), one line each."""


async def _no_check() -> None:
    return None


class TextCodes:
    """The member's text readers, polled until the site's code arrives."""

    def __init__(
        self,
        readers: Sequence[TextReader],
        *,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        if not readers:
            msg = "at least one text reader is needed"
            raise ValueError(msg)
        self._readers = list(readers)
        self._clock = clock
        self._sleep = sleep

    @property
    def readers(self) -> tuple[TextReader, ...]:
        """The readers, for the settings page and ``doctor``."""
        return tuple(self._readers)

    async def fetch(
        self,
        request: TextCodeRequest,
        *,
        still_running: Callable[[], Awaitable[None]] = _no_check,
    ) -> TextCodeResult:
        """Read until the code arrives or ``request.deadline`` passes.
        ``still_running`` raises to stop the wait (kill switch, pause)."""
        earliest = request.requested_at - _SLACK
        due = dict.fromkeys(range(len(self._readers)), self._clock())
        unavailable: dict[int, str] = {}
        reads = 0
        while True:
            await still_running()
            now = self._clock()
            for index, reader in enumerate(self._readers):
                if index in unavailable or due[index] > now:
                    continue
                due[index] = now + timedelta(seconds=reader.poll_seconds)
                try:
                    texts = await reader.texts_since(earliest)
                except TextsUnavailable as exc:
                    unavailable[index] = f"{reader.name}: {exc.detail}"
                    _log.info("text reader unavailable: %s", reader.name)
                    continue
                reads += 1
                code = pick_code(
                    texts, request.site_words, earliest=earliest, latest=request.deadline
                )
                if code is not None:
                    return TextCodeResult(code=SecretStr(code), reads=reads)
            if len(unavailable) == len(self._readers):
                break
            now = self._clock()
            if now >= request.deadline:
                break
            waiting = [due[i] for i in due if i not in unavailable]
            pause = (min(waiting) - now).total_seconds() if waiting else 0.0
            await self._sleep(max(0.5, min(pause, (request.deadline - now).total_seconds())))
        return TextCodeResult(reads=reads, unavailable=tuple(unavailable.values()))
