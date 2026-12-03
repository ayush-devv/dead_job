"""The screener: every job-fit rule in one place (A4, A8, LOC1-LOC7, BF13-BF17).

:meth:`Screener.screen` runs all rules on a posting and returns a
:class:`~snoozehire.contracts.jobs.ScreeningDecision` listing every failing rule with
its reason (PR-6). Rules that need the JD (stack, years, language, salary, clearance)
pass when the JD is missing or says nothing, and the reason text says so.

:meth:`Screener.prescreen` runs only the rules a search-result card can answer (title,
company, location, history), so LinkedIn job pages are opened only for cards that might
pass. That saves the shared LinkedIn budget (S1, sizing §1).

A location that stays unknown after reading the JD is skipped and, by default,
parked so the member can say where the job is (LOC5). Ghost and repost observations
(BF20) are attached as information only: they never change eligibility.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from snoozehire.contracts.config import SnoozeHireConfig, UnknownLocationPolicy
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    Location,
    Observation,
    ParkInfo,
    ParkReason,
    ScreenCode,
    ScreeningDecision,
    ScreeningReason,
    WorkMode,
)
from snoozehire.contracts.resume import FactBank, JdExtraction, Profile

from .authorization import check_work_authorization
from .history import ApplicationHistory
from .language import detect_language, missing_languages, spoken_language_demands
from .locations import LocationCheck, LocationResolver, LocationStatus, check_location
from .roles import infer_level, role_family, years_required
from .rules import blocklisted, clearance_required, find_bad_word, scam_signal, title_excluded
from .salary import check_pay_floor, parse_salary
from .skills import SkillVocabulary, stack_match

__all__ = ["CLOSED_EXTRA", "PrescreenVerdict", "Screener"]

_MIN_STACK_TERMS = 2
"""Fewer skills than this named in a JD: the stack match is too thin to skip on."""

CLOSED_EXTRA = "closed"
"""``JobPosting.extras`` flag a source sets to ``"true"`` when the posting says it no
longer accepts applications (BF1 signal from the source page)."""


@dataclass(frozen=True, slots=True)
class PrescreenVerdict:
    """Card-level verdict: ``keep`` False means do not spend a page load on the JD."""

    keep: bool
    reasons: tuple[ScreeningReason, ...] = ()


def _reason(code: ScreenCode, detail: str) -> ScreeningReason:
    return ScreeningReason(code=code, detail=detail)


def now_utc() -> datetime:
    """The current time, timezone-aware (UTC)."""
    return datetime.now(UTC)


class Screener:
    """Screens postings for one member (A4). Pure: no I/O, no model, no network."""

    def __init__(
        self,
        config: SnoozeHireConfig,
        *,
        profile: Profile | None = None,
        fact_bank: FactBank | None = None,
        resolver: LocationResolver | None = None,
        vocabulary: SkillVocabulary | None = None,
    ) -> None:
        self.config = config
        self.profile = profile
        self.fact_bank = fact_bank
        self.resolver = resolver or LocationResolver.from_config(config.locations)
        self.vocabulary = vocabulary or SkillVocabulary.default()

    # ----------------------------------------------------------------- card rules

    def _title_rules(self, posting: JobPosting, jd: JdExtraction | None) -> list[ScreeningReason]:
        cfg = self.config.screening
        out: list[ScreeningReason] = []
        role = role_family(posting.title)
        if role.family is None:
            out.append(_reason(ScreenCode.ROLE_FAMILY, role.detail))
        elif role.family not in cfg.role_families:
            out.append(
                _reason(
                    ScreenCode.ROLE_FAMILY,
                    f"role family {role.family.value} is not in your list",
                )
            )
        excluded = title_excluded(posting.title, cfg.title_exclude)
        if excluded is not None:
            out.append(_reason(ScreenCode.TITLE_EXCLUDE, f"title contains '{excluded}'"))
        level = (jd.level if jd else None) or infer_level(posting.title, posting.seniority)
        if cfg.levels and level is not None and level not in cfg.levels:
            wanted = ", ".join(lv.value for lv in cfg.levels)
            out.append(_reason(ScreenCode.LEVEL, f"level {level.value} is not one of {wanted}"))
        blocked = blocklisted(posting.company, cfg.company_blocklist)
        if blocked is not None:
            out.append(_reason(ScreenCode.BLOCKLIST, f"company is on your blocklist ({blocked})"))
        return out

    def _history_rules(
        self,
        posting: JobPosting,
        history: ApplicationHistory | None,
        now: datetime,
        exclude_id: str | None,
    ) -> list[ScreeningReason]:
        if history is None:
            return []
        caps = self.config.caps
        return history.check(
            posting,
            now=now,
            cooldown_days=caps.reapply_cooldown_days,
            company_cap=caps.active_applications_per_company,
            exclude_id=exclude_id,
        )

    def _locations(self, posting: JobPosting, jd: JdExtraction | None) -> list[Location]:
        if posting.locations or jd is None:
            return list(posting.locations)
        out: list[Location] = []
        for raw in jd.locations:
            out.extend(self.resolver.parse(raw))
        return out

    def _location_check(
        self, posting: JobPosting, jd: JdExtraction | None, *, with_text: bool
    ) -> LocationCheck:
        work_mode = posting.work_mode
        if work_mode is WorkMode.UNKNOWN and jd is not None:
            work_mode = jd.work_mode
        text = "\n".join(t for t in (posting.description, posting.company_about or "") if t)
        return check_location(
            self._locations(posting, jd),
            work_mode=work_mode,
            config=self.config.locations,
            resolver=self.resolver,
            text=text if with_text else "",
        )

    def prescreen(
        self,
        posting: JobPosting,
        *,
        history: ApplicationHistory | None = None,
        now: datetime | None = None,
        exclude_id: str | None = None,
    ) -> PrescreenVerdict:
        """Card-level screening: title, company, location and history only.

        An unknown location passes here (the JD may say where), a clear mismatch fails.
        """
        moment = now or now_utc()
        reasons = self._title_rules(posting, None)
        loc = self._location_check(posting, None, with_text=False)
        if loc.status is LocationStatus.MISMATCH and loc.code is not None:
            reasons.append(_reason(loc.code, loc.detail))
        reasons.extend(self._history_rules(posting, history, moment, exclude_id))
        return PrescreenVerdict(keep=not reasons, reasons=tuple(reasons))

    # ----------------------------------------------------------------- JD rules

    def _jd_rules(
        self, posting: JobPosting, jd: JdExtraction | None
    ) -> tuple[list[ScreeningReason], float | None, list[str]]:
        cfg = self.config.screening
        text = posting.description
        about = posting.company_about or ""
        failures: list[ScreeningReason] = []
        notes: list[str] = []
        scam = scam_signal(f"{text}\n{about}")
        if scam is not None:
            failures.append(_reason(ScreenCode.SCAM, f"scam sign in the posting: '{scam}'"))
        bad = find_bad_word(
            [("JD", text), ("company about", about)], cfg.bad_words, cfg.bad_word_exceptions
        )
        if bad is not None:
            failures.append(_reason(ScreenCode.BAD_WORDS, f"'{bad.word}' in the {bad.where}"))
        clearance = "clearance required" if jd and jd.clearance_required else None
        clearance = clearance or clearance_required(text)
        if clearance and not cfg.allow_clearance_required:
            failures.append(_reason(ScreenCode.CLEARANCE, f"the JD needs '{clearance}'"))
        failures.extend(self._years_rule(text, jd))
        stack_score, stack_failure, stack_note = self._stack_rule(text, jd)
        if stack_failure is not None:
            failures.append(stack_failure)
        notes.append(stack_note)
        salary = posting.salary or (jd.salary if jd else None)
        if salary is None and text:
            country = next((loc.country for loc in posting.locations if loc.country), None)
            salary = parse_salary(text, country=country)
        pay = check_pay_floor(salary, cfg.pay_floor)
        if not pay.ok:
            failures.append(_reason(ScreenCode.SALARY, pay.detail))
        failures.extend(self._language_rule(posting, jd))
        return failures, stack_score, notes

    def _years_rule(self, text: str, jd: JdExtraction | None) -> list[ScreeningReason]:
        ceiling = self.config.screening.years_ceiling
        if ceiling is None:
            return []
        required = jd.years_min if jd and jd.years_min is not None else None
        if required is None:
            found = years_required(text)
            required = found.min_years if found else None
        if required is not None and required > ceiling:
            return [
                _reason(
                    ScreenCode.YEARS,
                    f"needs {required:g}+ years; your ceiling is {ceiling:g}",
                )
            ]
        return []

    def _stack_rule(
        self, text: str, jd: JdExtraction | None
    ) -> tuple[float | None, ScreeningReason | None, str]:
        if self.fact_bank is None:
            return None, None, "no fact bank: stack match not checked"
        if jd is not None and (jd.required_skills or jd.nice_to_have_skills):
            required, nice = list(jd.required_skills), list(jd.nice_to_have_skills)
        else:
            found = self.vocabulary.requirements(text)
            required, nice = list(found.required), list(found.nice_to_have)
        match = stack_match(required, nice, self.fact_bank.skills(), self.vocabulary)
        minimum = self.config.screening.min_stack_match
        if len(set(required) | set(nice)) < _MIN_STACK_TERMS:
            # Seen live: "0% (missing system design)" from one named skill skipped a job.
            # Too few skills named to judge the fit: never a reason to skip.
            return match.score, None, f"{match.detail} (too few skills named to judge)"
        if match.score is not None and match.score < minimum:
            detail = f"{match.detail}; minimum is {minimum:.0%}"
            return match.score, _reason(ScreenCode.STACK_MATCH, detail), match.detail
        return match.score, None, match.detail

    def _language_rule(self, posting: JobPosting, jd: JdExtraction | None) -> list[ScreeningReason]:
        loc_cfg = self.config.locations
        out: list[ScreeningReason] = []
        language = posting.description_language or (jd.language if jd else None)
        if language is None and posting.description:
            guess = detect_language(posting.description)
            language = guess.code if guess else None
        allowed = {code.lower() for code in loc_cfg.jd_languages}
        if language is not None and language.lower() not in allowed:
            out.append(
                _reason(
                    ScreenCode.LANGUAGE,
                    f"JD is in '{language}'; you apply in {', '.join(sorted(allowed))}",
                )
            )
        demanded = set(spoken_language_demands(posting.description))
        if jd is not None:
            demanded.update(code.lower() for code in jd.required_spoken_languages)
        missing = missing_languages(demanded, loc_cfg.spoken_languages)
        if missing:
            out.append(_reason(ScreenCode.LANGUAGE, f"the JD needs spoken {', '.join(missing)}"))
        return out

    # ----------------------------------------------------------------- screen

    def screen(
        self,
        posting: JobPosting,
        *,
        history: ApplicationHistory | None = None,
        jd: JdExtraction | None = None,
        observations: Sequence[Observation] = (),
        now: datetime | None = None,
        exclude_id: str | None = None,
    ) -> ScreeningDecision:
        """Run every rule and decide (A4). ``exclude_id`` is the opportunity being screened,
        so it never counts against itself in the A8 history checks."""
        moment = now or now_utc()
        observed = list(observations)
        if posting.extras.get(CLOSED_EXTRA) == "true":
            return ScreeningDecision(
                eligible=False,
                outcome=LifecycleState.SCREENED_CLOSED,
                reasons=[_reason(ScreenCode.CLOSED, "the posting no longer accepts applications")],
                observations=observed,
                decided_at=moment,
            )
        failures = self._title_rules(posting, jd)
        jd_failures, stack_score, notes = self._jd_rules(posting, jd)
        failures.extend(jd_failures)
        loc = self._location_check(posting, jd, with_text=True)
        location_unknown = loc.status is LocationStatus.UNKNOWN
        if loc.status is LocationStatus.MISMATCH and loc.code is not None:
            failures.append(_reason(loc.code, loc.detail))
        if loc.status is LocationStatus.MATCH:
            countries = [m.country for m in loc.matched if m.country]
            auth = check_work_authorization(countries, self.profile, posting.description)
            if not auth.ok:
                failures.append(_reason(ScreenCode.WORK_AUTHORIZATION, auth.detail))
            notes.append(auth.detail)
        failures.extend(self._history_rules(posting, history, moment, exclude_id))
        if failures or location_unknown:
            return self._skipped(failures, loc, location_unknown, stack_score, observed, moment)
        if not posting.description:
            notes.append("JD not available: JD rules not applied")
        summary = "; ".join(n for n in (loc.detail, *notes) if n)
        return ScreeningDecision(
            eligible=True,
            outcome=LifecycleState.SCREENED_ELIGIBLE,
            reasons=[_reason(ScreenCode.OK, summary)],
            observations=observed,
            stack_match=stack_score,
            decided_at=moment,
        )

    def _skipped(
        self,
        failures: list[ScreeningReason],
        loc: LocationCheck,
        location_unknown: bool,
        stack_score: float | None,
        observations: list[Observation],
        moment: datetime,
    ) -> ScreeningDecision:
        reasons = list(failures)
        park: ParkInfo | None = None
        if location_unknown:
            reasons.append(_reason(ScreenCode.LOCATION_UNKNOWN, loc.detail))
            policy = self.config.locations.unknown_location
            if not failures and policy is UnknownLocationPolicy.PARK:
                park = ParkInfo(
                    reason=ParkReason.LOCATION_UNKNOWN,
                    detail=loc.detail,
                    action="Say where this job is (city or remote), then resume it.",
                    step="screening",
                    parked_at=moment,
                )
        return ScreeningDecision(
            eligible=False,
            outcome=LifecycleState.SCREENED_SKIPPED,
            reasons=reasons,
            observations=observations,
            stack_match=stack_score,
            park=park,
            decided_at=moment,
        )
