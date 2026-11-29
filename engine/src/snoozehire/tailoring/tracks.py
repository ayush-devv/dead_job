"""Resume track selection (ON5, C2). Pure code, no model.

A member can keep several tracks (for example backend, AI, full stack), each with
``include_keywords``, ``exclude_keywords`` and preferred ``fact_ids``. For a JD the best
track is the one whose include keywords match the most of the JD (title and required
skills count double); a track with any matching exclude keyword is never chosen. Ties
and JDs that match nothing go to the default track.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from snoozehire.contracts.resume import FactBankItem, JdExtraction, ResumeTrack
from snoozehire.scoring.terms import canonical_skill, contains_any, fold, skill_alternatives

__all__ = ["TrackChoice", "order_by_track", "score_track", "select_track"]


@dataclass(frozen=True, slots=True)
class TrackChoice:
    """The chosen track and the per-track scores, for the run report (C2)."""

    track: ResumeTrack | None
    scores: dict[str, float]
    excluded: tuple[str, ...]


def _matches(text: str, keyword: str, synonyms: dict[str, list[str]]) -> bool:
    return contains_any(text, skill_alternatives(keyword, synonyms)) is not None


def score_track(track: ResumeTrack, jd: JdExtraction) -> float | None:
    """The track's fit for ``jd``, or None when an exclude keyword matches."""
    title = fold(jd.title)
    required = fold("\n".join(jd.required_skills))
    rest = fold("\n".join([*jd.nice_to_have_skills, *jd.keywords]))
    everything = "\n".join([title, required, rest])
    if any(_matches(everything, k, jd.synonyms) for k in track.exclude_keywords):
        return None
    score = 0.0
    for keyword in track.include_keywords:
        if _matches(title, keyword, jd.synonyms):
            score += 2.0
        if _matches(required, keyword, jd.synonyms):
            score += 2.0
        elif _matches(rest, keyword, jd.synonyms):
            score += 1.0
    return score


def select_track(tracks: Sequence[ResumeTrack], jd: JdExtraction) -> TrackChoice:
    """Pick the best track for ``jd`` (C2). Returns ``track=None`` only when no track is
    eligible (there are none, or every one is excluded)."""
    scores: dict[str, float] = {}
    excluded: list[str] = []
    for track in tracks:
        value = score_track(track, jd)
        if value is None:
            excluded.append(track.id)
        else:
            scores[track.id] = value
    eligible = [t for t in tracks if t.id in scores]
    if not eligible:
        return TrackChoice(track=None, scores=scores, excluded=tuple(excluded))
    best = max(scores[t.id] for t in eligible)
    leaders = [t for t in eligible if scores[t.id] == best]
    default = next((t for t in leaders if t.default), None)
    if best == 0:
        default = next((t for t in eligible if t.default), None) or default
    chosen = default or leaders[0]
    return TrackChoice(track=chosen, scores=scores, excluded=tuple(excluded))


def order_by_track(
    items: Sequence[FactBankItem], track: ResumeTrack | None, jd: JdExtraction | None = None
) -> list[FactBankItem]:
    """``items`` ordered by the track's preferred facts first, then by how many JD terms
    they mention, then in their original order (stable)."""
    preferred = {fid: i for i, fid in enumerate(track.fact_ids)} if track else {}
    terms = (
        [*jd.required_skills, *jd.required_skills, *jd.nice_to_have_skills, *jd.keywords]
        if jd
        else []
    )
    wanted = [canonical_skill(t) for t in terms]

    def relevance(item: FactBankItem) -> int:
        text = fold("\n".join([item.text, *item.skills]))
        return sum(1 for t in wanted if contains_any(text, skill_alternatives(t)) is not None)

    indexed = list(enumerate(items))
    indexed.sort(
        key=lambda pair: (
            preferred.get(pair[1].id, len(preferred)),
            -relevance(pair[1]),
            pair[0],
        )
    )
    return [item for _, item in indexed]
