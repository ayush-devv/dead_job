"""JD language and spoken-language demands (LOC7).

Jobs can be anywhere, so the member lists the JD languages they apply in (default
English) and the languages they speak. A JD written in another language is skipped, and
so is a JD that demands a spoken language the member does not list.

Detection uses ``langdetect`` with a fixed seed, so the same text always gives the same
answer. Short texts are not judged: a two-line card says too little.
"""

from __future__ import annotations

import importlib
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import cast

__all__ = [
    "LANGUAGE_NAMES",
    "LanguageGuess",
    "detect_language",
    "missing_languages",
    "spoken_language_demands",
]

MIN_DETECT_CHARS = 120
"""Texts shorter than this are not language-checked."""

MIN_DETECT_PROBABILITY = 0.80

LANGUAGE_NAMES: dict[str, str] = {
    "english": "en",
    "german": "de",
    "french": "fr",
    "spanish": "es",
    "italian": "it",
    "portuguese": "pt",
    "dutch": "nl",
    "polish": "pl",
    "swedish": "sv",
    "danish": "da",
    "norwegian": "no",
    "finnish": "fi",
    "czech": "cs",
    "hungarian": "hu",
    "romanian": "ro",
    "greek": "el",
    "turkish": "tr",
    "russian": "ru",
    "ukrainian": "uk",
    "hebrew": "he",
    "arabic": "ar",
    "japanese": "ja",
    "korean": "ko",
    "mandarin": "zh",
    "cantonese": "zh",
    "chinese": "zh",
    "vietnamese": "vi",
    "thai": "th",
    "indonesian": "id",
    "bahasa": "id",
    "malay": "ms",
    "hindi": "hi",
    "bengali": "bn",
    "marathi": "mr",
    "tamil": "ta",
    "telugu": "te",
    "kannada": "kn",
    "malayalam": "ml",
    "gujarati": "gu",
    "punjabi": "pa",
}
"""Spoken-language names recognised in JDs -> ISO 639-1 codes."""

_NAMES = "|".join(sorted(LANGUAGE_NAMES, key=len, reverse=True))
_LIST = rf"(?:{_NAMES})(?:\s*(?:,|and|&|/|or)\s*(?:{_NAMES}))*"
_NAME_RE = re.compile(rf"\b(?:{_NAMES})\b", re.IGNORECASE)
_DEMAND_BEFORE = re.compile(
    rf"\b(?:fluent|fluency|native|proficient|proficiency|business[ -]level|"
    rf"professional[ -]level|working knowledge|excellent|strong|written and spoken|"
    rf"spoken and written|must speak|ability to speak|speak|speaks|speaking)\b"
    rf"[^.\n;]{{0,40}}?\b(?P<langs>{_LIST})\b",
    re.IGNORECASE,
)
_DEMAND_AFTER = re.compile(
    rf"\b(?P<langs>{_LIST})\b[^.\n;]{{0,25}}?\b(?:speaker|speaking|fluency|is required|"
    rf"required|is mandatory|mandatory|is a must|must|native|C1|C2|B2)\b",
    re.IGNORECASE,
)
_OPTIONAL = re.compile(
    r"\b(?:nice to have|a plus|is a plus|bonus|preferred|advantage|advantageous|optional|"
    r"not required|beneficial)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class LanguageGuess:
    """A detected language and the detector's probability."""

    code: str
    probability: float


type _DetectLangs = Callable[[str], list[object]]

_lock = threading.Lock()
_detector: _DetectLangs | None = None


def _load_detector() -> _DetectLangs:
    """Import langdetect once, with a fixed seed for deterministic results."""
    global _detector
    with _lock:
        if _detector is None:
            module = importlib.import_module("langdetect")
            factory = importlib.import_module("langdetect.detector_factory")
            factory.DetectorFactory.seed = 0
            _detector = cast("_DetectLangs", module.detect_langs)
        return _detector


def detect_language(text: str) -> LanguageGuess | None:
    """Return the language of ``text``, or None when it is too short or unclear."""
    sample = re.sub(r"\s+", " ", text).strip()
    if len(sample) < MIN_DETECT_CHARS:
        return None
    try:
        guesses = _load_detector()(sample[:5000])
    except Exception:  # langdetect raises LangDetectException on odd input
        return None
    if not guesses:
        return None
    best = guesses[0]
    code = str(getattr(best, "lang", "")).split("-", 1)[0].lower()
    probability = float(cast("float", getattr(best, "prob", 0.0)))
    if not code or probability < MIN_DETECT_PROBABILITY:
        return None
    return LanguageGuess(code=code, probability=probability)


def spoken_language_demands(text: str) -> frozenset[str]:
    """ISO codes of spoken languages a JD demands ("fluent German", "French C1").

    Mentions in a "nice to have" sentence do not count.
    """
    codes: set[str] = set()
    for sentence in re.split(r"(?<=[.!?\n;])\s+", text):
        if _OPTIONAL.search(sentence):
            continue
        for pattern in (_DEMAND_BEFORE, _DEMAND_AFTER):
            for match in pattern.finditer(sentence):
                for name in _NAME_RE.findall(match.group("langs")):
                    codes.add(LANGUAGE_NAMES[name.lower()])
    return frozenset(codes)


def missing_languages(demanded: Iterable[str], spoken: Iterable[str]) -> list[str]:
    """Demanded languages the member does not speak, sorted."""
    have = {s.strip().lower() for s in spoken}
    return sorted({d.strip().lower() for d in demanded} - have)
