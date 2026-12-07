"""Location aliases, parsing and matching (LOC1-LOC6).

The alias table ships as data (``data/locations.yaml``, LOC2) and members can add
aliases in their config (``locations.extra_aliases``). :class:`LocationResolver` turns
free text such as ``"Gurgaon, Haryana, India (Hybrid)"`` or ``"Delhi/NCR"`` into
canonical :class:`~snoozehire.contracts.jobs.Location` records, and
:func:`check_location` decides whether a posting's locations match the member's
targets: any listed location may match (LOC3), remote jobs follow their own switch
(LOC4), an unknown location is reported as unknown so the caller can park it (LOC5),
and every source's results are re-checked here (LOC6).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from importlib import resources

import yaml
from pydantic import BaseModel, ConfigDict, Field

from snoozehire.contracts.config import LocationConfig, RemoteMode
from snoozehire.contracts.jobs import Location, ScreenCode, WorkMode

__all__ = [
    "CityEntry",
    "CountryEntry",
    "LocationCheck",
    "LocationResolver",
    "LocationStatus",
    "LocationTable",
    "LocationTableData",
    "MetroEntry",
    "RegionEntry",
    "check_location",
    "fold",
]


def fold(text: str) -> str:
    """Fold text for matching: strip accents, lower-case, ``&`` -> ``and``, and turn every
    run of non-alphanumeric characters into one space ("Delhi/NCR" -> "delhi ncr")."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    plain = plain.lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


# --------------------------------------------------------------------------- table


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CountryEntry(_Entry):
    """One country of the alias table."""

    name: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list[str])


class RegionEntry(_Entry):
    """A state or province: tells the country, never expands to cities."""

    name: str = Field(min_length=1)
    country: str = Field(pattern=r"^[A-Z]{2}$")
    aliases: list[str] = Field(default_factory=list[str])
    codes: list[str] = Field(default_factory=list[str])


class CityEntry(_Entry):
    """A city with its canonical name and aliases (LOC2)."""

    name: str = Field(min_length=1)
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    region: str | None = None
    aliases: list[str] = Field(default_factory=list[str])


class MetroEntry(_Entry):
    """A region label that stands for several cities, e.g. "Delhi NCR" (LOC2)."""

    name: str = Field(min_length=1)
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    aliases: list[str] = Field(default_factory=list[str])
    cities: list[str] = Field(min_length=1)


class LocationTableData(_Entry):
    """The validated content of ``locations.yaml``."""

    version: int = Field(ge=1)
    countries: dict[str, CountryEntry]
    regions: list[RegionEntry] = Field(default_factory=list[RegionEntry])
    cities: list[CityEntry] = Field(default_factory=list[CityEntry])
    metros: list[MetroEntry] = Field(default_factory=list[MetroEntry])


_AREA_PREFIXES = ("greater ",)
_AREA_SUFFIXES = (
    " metropolitan region",
    " metropolitan area",
    " metro area",
    " area",
    " region",
    " district",
    # Seen live (LinkedIn): "Pune Division" skipped 30 jobs in a day as not a target.
    " division",
    " urban",
    # Seen live (LinkedIn): "Pune City" (10 jobs) and "Bengaluru East" (2). Tried only
    # after the full name, and only to find a city, so "Kansas City" stays itself.
    " city",
    " east",
    " west",
    " north",
    " south",
    " central",
)
_TEXT_ALIAS_MIN = 4
"""Aliases shorter than this ("hyd", "sf") are too ambiguous to look for in a JD."""


class LocationTable:
    """Lookup structures over :class:`LocationTableData`."""

    def __init__(self, data: LocationTableData) -> None:
        self.data = data
        self._countries: dict[str, str] = {}
        self._country_names: dict[str, str] = {}
        for code, entry in data.countries.items():
            self._country_names[code] = entry.name
            for key in (code, entry.name, *entry.aliases):
                self._countries.setdefault(fold(key), code)
        self._regions: dict[str, RegionEntry] = {}
        self._region_codes: dict[str, RegionEntry] = {}
        for region in data.regions:
            for key in (region.name, *region.aliases):
                self._regions.setdefault(fold(key), region)
            for code in region.codes:
                self._region_codes.setdefault(fold(code), region)
        self._cities: dict[str, list[CityEntry]] = {}
        for city in data.cities:
            for key in dict.fromkeys(fold(k) for k in (city.name, *city.aliases)):
                self._cities.setdefault(key, []).append(city)
        self._metros: dict[str, MetroEntry] = {}
        for metro in data.metros:
            for key in (metro.name, *metro.aliases):
                self._metros.setdefault(fold(key), metro)
        self._text_pattern = self._build_text_pattern()

    @classmethod
    def default(cls) -> LocationTable:
        """The shipped table (``snoozehire/screening/data/locations.yaml``), loaded once."""
        return _default_table()

    def with_extra_aliases(self, extra: Mapping[str, Sequence[str]]) -> LocationTable:
        """Return a copy with member-supplied aliases added (``locations.extra_aliases``).

        A key naming a known city or metro gains the aliases; an unknown key becomes a
        new city without a country.
        """
        if not extra:
            return self
        cities = list(self.data.cities)
        metros = list(self.data.metros)
        for canonical, aliases in extra.items():
            key = fold(canonical)
            metro_at = next((i for i, m in enumerate(metros) if fold(m.name) == key), None)
            city_at = next((i for i, c in enumerate(cities) if fold(c.name) == key), None)
            if metro_at is not None:
                old = metros[metro_at]
                metros[metro_at] = old.model_copy(update={"aliases": [*old.aliases, *aliases]})
            elif city_at is not None:
                old_city = cities[city_at]
                cities[city_at] = old_city.model_copy(
                    update={"aliases": [*old_city.aliases, *aliases]}
                )
            else:
                cities.append(CityEntry(name=canonical.strip(), aliases=list(aliases)))
        data = self.data.model_copy(update={"cities": cities, "metros": metros})
        return LocationTable(LocationTableData.model_validate(data.model_dump()))

    # ----------------------------------------------------------------- lookups

    def cities(self, key: str) -> list[CityEntry]:
        """City entries for a folded key (several when a name exists in two countries)."""
        return self._cities.get(key, [])

    def metro(self, key: str) -> MetroEntry | None:
        """The metro (region label) for a folded key."""
        return self._metros.get(key)

    def country(self, key: str) -> str | None:
        """ISO code for a folded country name, alias or code."""
        return self._countries.get(key)

    def country_name(self, code: str) -> str | None:
        """Display name of an ISO code."""
        return self._country_names.get(code.upper())

    def region(self, key: str) -> RegionEntry | None:
        """State or province by folded full name or alias."""
        return self._regions.get(key)

    def region_code(self, key: str) -> RegionEntry | None:
        """State or province by folded postal code ("tx")."""
        return self._region_codes.get(key)

    def _build_text_pattern(self) -> re.Pattern[str]:
        keys = {k for k in (*self._cities, *self._metros) if len(k) >= _TEXT_ALIAS_MIN}
        alternation = "|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True))
        return re.compile(rf"\b(?:{alternation})\b") if alternation else re.compile(r"(?!)")

    def countries_in(self, folded_text: str) -> frozenset[str]:
        """ISO codes whose name or long alias appears in ``folded_text``."""
        return frozenset(
            code
            for key, code in self._countries.items()
            if len(key) >= _TEXT_ALIAS_MIN and re.search(rf"\b{re.escape(key)}\b", folded_text)
        )

    def text_matches(self, folded_text: str) -> list[str]:
        """Folded city or metro keys mentioned in ``folded_text``, in order, unique."""
        found = (m.group(0) for m in self._text_pattern.finditer(folded_text))
        return list(dict.fromkeys(found))


@cache
def _default_table() -> LocationTable:
    text = (
        resources.files("snoozehire.screening")
        .joinpath("data/locations.yaml")
        .read_text(encoding="utf-8")
    )
    return LocationTable(LocationTableData.model_validate(yaml.safe_load(text)))


# --------------------------------------------------------------------------- parsing

_REMOTE_WORDS = re.compile(
    r"\b(?:fully remote|100 remote|remote first|remote|work from home|wfh|work from anywhere|"
    r"anywhere|worldwide|distributed|virtual)\b"
)
_STRIP_WORDS = re.compile(
    r"\b(?:fully remote|100 remote|remote first|remote|work from home|wfh|work from anywhere|"
    r"anywhere|worldwide|distributed|virtual|hybrid|on site|onsite|in office|office based|"
    r"multiple locations|various locations|locations?|based|only)\b"
)
_SEGMENT_SPLIT = re.compile(r"\s*(?:;|\||\n|\s/\s|\s+or\s+|\s&\s|\s+and\s+)\s*", re.IGNORECASE)
_PART_SPLIT = re.compile(r"\s*,\s*|\s+[-\u2013\u2014]\s+|\s*\(\s*|\s*\)\s*")
_TEXT_REMOTE = re.compile(
    r"\b(?:fully remote|100 remote|remote first|remote role|remote position|remote job|"
    r"remote opportunity|work from anywhere|work from home|this role is remote|"
    r"position is remote|remote within|remote in|remote across)\b"
)


@dataclass(frozen=True, slots=True)
class _Part:
    kind: str  # city | metro | country | region | code | unknown
    text: str
    cities: tuple[CityEntry, ...] = ()
    metro: MetroEntry | None = None
    country: str | None = None
    region: RegionEntry | None = None


def _area_stripped(key: str) -> str | None:
    stripped = key
    for prefix in _AREA_PREFIXES:
        if stripped.startswith(prefix):
            stripped = stripped[len(prefix) :]
    for suffix in _AREA_SUFFIXES:
        if stripped.endswith(suffix):
            stripped = stripped[: -len(suffix)]
            break
    stripped = stripped.strip()
    return stripped if stripped and stripped != key else None


class LocationResolver:
    """Parses and canonicalises locations with the alias table (LOC2)."""

    def __init__(
        self,
        table: LocationTable | None = None,
        *,
        extra_aliases: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        base = table or LocationTable.default()
        self.table = base.with_extra_aliases(extra_aliases or {})

    @classmethod
    def from_config(cls, config: LocationConfig) -> LocationResolver:
        """A resolver with the member's extra aliases (LOC2)."""
        return cls(extra_aliases=config.extra_aliases)

    # ----------------------------------------------------------------- parts

    def _classify(self, text: str, index: int) -> _Part | None:
        key = _STRIP_WORDS.sub(" ", fold(text))
        key = re.sub(r"\s+", " ", key).strip()
        key = re.sub(r"^(?:in|within|across|from)\s+(?=\S)", "", key)
        if not key:
            return None
        for candidate in (key, _area_stripped(key)):
            if candidate is None:
                continue
            metro = self.table.metro(candidate)
            if metro is not None:
                return _Part("metro", text, metro=metro, country=metro.country)
            cities = self.table.cities(candidate)
            if cities:
                return _Part("city", text, cities=tuple(cities))
        if len(key) > 2:
            code = self.table.country(key)
            if code is not None:
                return _Part("country", text, country=code)
            region = self.table.region(key)
            if region is not None:
                return _Part("region", text, region=region, country=region.country)
        else:
            country = self.table.country(key)
            region = self.table.region_code(key) if index > 0 else None
            if country is not None or region is not None:
                return _Part("code", text, country=country, region=region)
        return _Part("unknown", text)

    def _segments(self, raw: str) -> list[str]:
        out: list[str] = []
        for segment in _SEGMENT_SPLIT.split(raw):
            segment = segment.strip()
            if not segment:
                continue
            if "/" in segment and self.table.metro(fold(segment)) is None:
                pieces = [p.strip() for p in segment.split("/") if p.strip()]
                if len(pieces) > 1 and all(
                    (part := self._classify(p, 0)) is not None and part.kind in {"city", "metro"}
                    for p in pieces
                ):
                    out.extend(pieces)
                    continue
            out.append(segment)
        return out

    def parse(self, raw: str, *, default_country: str | None = None) -> list[Location]:
        """Parse one location string into canonical locations.

        ``"Pune, Maharashtra, India"`` gives one location; ``"Pune / Hyderabad"`` and
        ``"Bengaluru; Hyderabad"`` give two; ``"Delhi NCR"`` gives its member cities
        (LOC2); ``"India (Remote)"`` gives a remote location in IN. ``default_country``
        fills in the country when the text has none (e.g. a source searched one country).
        """
        results: list[Location] = []
        for segment in self._segments(raw):
            results.extend(self._parse_segment(raw, segment, default_country))
        return results

    def _parse_segment(self, raw: str, segment: str, default_country: str | None) -> list[Location]:
        remote = bool(_REMOTE_WORDS.search(fold(segment)))
        texts = [t for t in _PART_SPLIT.split(segment) if t and t.strip()]
        parts = [p for i, t in enumerate(texts) if (p := self._classify(t.strip(), i)) is not None]
        explicit = next((p.country for p in parts if p.kind == "country"), None)
        region = next((p.region for p in parts if p.kind == "region"), None)
        places = [p for p in parts if p.kind in {"city", "metro"}]
        context = explicit or (region.country if region else None)
        for part in parts:
            if part.kind != "code":
                continue
            city_country = self._city_country(places, context)
            use_region = part.region is not None and (
                part.country is None
                or (city_country is not None and part.region.country == city_country)
                or (city_country is None and context is None and places == [])
            )
            if use_region and part.region is not None:
                region = region or part.region
                context = context or part.region.country
            elif part.country is not None:
                explicit = explicit or part.country
                context = explicit
        country = explicit or (region.country if region else None)
        if not places:
            first = parts[0] if parts else None
            if first is not None and first.kind == "unknown" and not remote:
                name = first.text.strip()
                return [
                    Location(
                        raw=raw,
                        city=name,
                        region=region.name if region else None,
                        country=country or default_country,
                        remote=remote,
                    )
                ]
            if country or region or remote:
                return [
                    Location(
                        raw=raw,
                        region=region.name if region else None,
                        country=country or default_country,
                        remote=remote,
                    )
                ]
            return []
        out: list[Location] = []
        for place in places:
            out.extend(self._place_locations(raw, place, country, region, default_country, remote))
        return out

    def _city_country(self, places: Sequence[_Part], context: str | None) -> str | None:
        for place in places:
            if place.kind == "metro":
                return place.country
            entry = self._pick_city(place.cities, context, None)
            if entry is not None and entry.country is not None:
                return entry.country
        return None

    @staticmethod
    def _pick_city(
        entries: Sequence[CityEntry], country: str | None, region: RegionEntry | None
    ) -> CityEntry | None:
        if not entries:
            return None
        if region is not None:
            for entry in entries:
                if entry.region is not None and fold(entry.region) == fold(region.name):
                    return entry
        if country is not None:
            for entry in entries:
                if entry.country == country:
                    return entry
        return entries[0]

    def _place_locations(
        self,
        raw: str,
        place: _Part,
        country: str | None,
        region: RegionEntry | None,
        default_country: str | None,
        remote: bool,
    ) -> list[Location]:
        if place.metro is not None:
            metro = place.metro
            return [
                self._city_location(raw, name, country or metro.country, metro.name, remote)
                for name in metro.cities
            ]
        entry = self._pick_city(place.cities, country, region)
        if entry is None:  # pragma: no cover - a city part always has entries
            return []
        return [
            Location(
                raw=raw,
                city=entry.name,
                region=entry.region or (region.name if region else None),
                country=country or entry.country or default_country,
                remote=remote,
            )
        ]

    def _city_location(
        self, raw: str, name: str, country: str | None, region: str | None, remote: bool
    ) -> Location:
        entry = self._pick_city(self.table.cities(fold(name)), country, None)
        return Location(
            raw=raw,
            city=entry.name if entry else name,
            region=region,
            country=country or (entry.country if entry else None),
            remote=remote,
        )

    # ----------------------------------------------------------------- helpers

    def canonical_city(self, name: str) -> str | None:
        """Canonical name of a city alias ("Gurgaon" -> "Gurugram"), or None if unknown."""
        key = fold(name)
        for candidate in (key, _area_stripped(key)):
            if candidate is None:
                continue
            entries = self.table.cities(candidate)
            if entries:
                return entries[0].name
        return None

    def normalize(self, location: Location) -> list[Location]:
        """Canonicalise a posting location; a region label expands to its cities."""
        if location.city:
            parsed = self.parse(location.city, default_country=location.country)
            if parsed and all(p.city for p in parsed):
                return [
                    p.model_copy(
                        update={
                            "raw": location.raw,
                            "country": location.country or p.country,
                            "region": location.region or p.region,
                            "remote": location.remote or p.remote,
                        }
                    )
                    for p in parsed
                ]
            return [location]
        parsed = self.parse(location.raw, default_country=location.country)
        if not parsed:
            return [location]
        if location.remote:
            return [p.model_copy(update={"remote": True}) for p in parsed]
        return parsed

    def target_cities(self, names: Iterable[str]) -> frozenset[str]:
        """Folded canonical names of the member's target cities, metros expanded (LOC2)."""
        keys: set[str] = set()
        for name in names:
            parsed = [p for p in self.parse(name) if p.city]
            if parsed:
                keys.update(fold(p.city) for p in parsed if p.city)
            elif fold(name):
                keys.add(fold(name))
        return frozenset(keys)

    def regions_of(self, names: Iterable[str]) -> frozenset[str]:
        """Folded states or provinces the given target cities lie in ("Pune" ->
        "maharashtra"), metros expanded."""
        return frozenset(
            fold(entry.region)
            for key in self.target_cities(names)
            for entry in self.table.cities(key)
            if entry.region
        )

    def countries_of(self, names: Iterable[str]) -> frozenset[str]:
        """Countries of the given city names (LOC4 default: remote within these)."""
        codes: set[str] = set()
        for name in names:
            codes.update(p.country for p in self.parse(name) if p.country)
        return frozenset(codes)

    def country_name(self, code: str) -> str | None:
        """Display name of an ISO country code."""
        return self.table.country_name(code)

    def country_of_text(self, text: str) -> str | None:
        """ISO code when ``text`` names exactly one country (by name or alias)."""
        codes = self.table.countries_in(fold(text))
        return next(iter(codes)) if len(codes) == 1 else None

    def find_in_text(self, text: str) -> list[Location]:
        """Locations mentioned in free text such as a JD (LOC5).

        Only unambiguous names (four or more characters) are looked for. A remote phrase
        ("fully remote", "remote within India") yields a remote location, with a country
        when exactly one country is named.
        """
        folded = fold(text)
        if not folded:
            return []
        found: list[Location] = []
        for key in self.table.text_matches(folded):
            metro = self.table.metro(key)
            if metro is not None:
                found.extend(
                    self._city_location("(description)", c, metro.country, metro.name, False)
                    for c in metro.cities
                )
                continue
            entry = self._pick_city(self.table.cities(key), None, None)
            if entry is not None:
                found.append(
                    Location(
                        raw="(description)",
                        city=entry.name,
                        region=entry.region,
                        country=entry.country,
                    )
                )
        if _TEXT_REMOTE.search(folded):
            found.append(
                Location(raw="(description)", country=self.country_of_text(text), remote=True)
            )
        unique: dict[tuple[str | None, str | None, bool], Location] = {}
        for loc in found:
            unique.setdefault((loc.city, loc.country, loc.remote), loc)
        return list(unique.values())


# --------------------------------------------------------------------------- matching


class LocationStatus(StrEnum):
    """Outcome of the location rule."""

    MATCH = "match"
    MISMATCH = "mismatch"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class LocationCheck:
    """Result of :func:`check_location` (LOC1-LOC5)."""

    status: LocationStatus
    matched: tuple[Location, ...] = ()
    code: ScreenCode | None = None
    detail: str = ""
    inferred: bool = False


@dataclass(frozen=True, slots=True)
class _Targets:
    cities: frozenset[str]
    countries: frozenset[str]
    remote: RemoteMode

    @property
    def anywhere(self) -> bool:
        return not self.cities and not self.countries


def _evaluate(loc: Location, targets: _Targets) -> tuple[LocationStatus, ScreenCode]:
    if loc.remote:
        if targets.remote is RemoteMode.NONE:
            return LocationStatus.MISMATCH, ScreenCode.REMOTE
        if targets.remote is RemoteMode.ANYWHERE or not targets.countries:
            return LocationStatus.MATCH, ScreenCode.OK
        if loc.country is None:
            return LocationStatus.UNKNOWN, ScreenCode.LOCATION_UNKNOWN
        if loc.country in targets.countries:
            return LocationStatus.MATCH, ScreenCode.OK
        return LocationStatus.MISMATCH, ScreenCode.REMOTE
    if targets.anywhere:
        return LocationStatus.MATCH, ScreenCode.OK
    if targets.cities:
        if loc.city:
            matched = fold(loc.city) in targets.cities
            return (
                (LocationStatus.MATCH, ScreenCode.OK)
                if matched
                else (LocationStatus.MISMATCH, ScreenCode.LOCATION)
            )
        if loc.country is not None and targets.countries and loc.country not in targets.countries:
            return LocationStatus.MISMATCH, ScreenCode.LOCATION
        return LocationStatus.UNKNOWN, ScreenCode.LOCATION_UNKNOWN
    if loc.country is None:
        return LocationStatus.UNKNOWN, ScreenCode.LOCATION_UNKNOWN
    if loc.country in targets.countries:
        return LocationStatus.MATCH, ScreenCode.OK
    return LocationStatus.MISMATCH, ScreenCode.LOCATION


def _describe(loc: Location) -> str:
    parts = [p for p in (loc.city or loc.region, loc.country) if p]
    text = ", ".join(parts) if parts else (loc.raw or "unknown")
    return f"{text} (remote)" if loc.remote else text


def _settle(
    loc: Location, targets: _Targets, regions: frozenset[str]
) -> tuple[LocationStatus, ScreenCode]:
    """:func:`_evaluate`, deciding the last unknowns once the JD said nothing either
    (LOC5). Seen live: "Remote" with no country, and "Maharashtra, India" with no city,
    sat parked as location unknown. A remote job that names no country does not rule the
    member's country out; a state with one of the member's cities in it matches, one
    without any does not."""
    status, code = _evaluate(loc, targets)
    if status is not LocationStatus.UNKNOWN:
        return status, code
    if loc.remote and loc.country is None:
        return LocationStatus.MATCH, ScreenCode.OK
    if not loc.remote and loc.city is None and loc.region and targets.cities:
        if fold(loc.region) in regions:
            return LocationStatus.MATCH, ScreenCode.OK
        return LocationStatus.MISMATCH, ScreenCode.LOCATION
    return status, code


def _judge(
    locations: Sequence[Location],
    targets: _Targets,
    evaluate: Callable[[Location, _Targets], tuple[LocationStatus, ScreenCode]] = _evaluate,
) -> LocationCheck:
    matched: list[Location] = []
    unknown: list[Location] = []
    mismatched: list[tuple[Location, ScreenCode]] = []
    for loc in locations:
        status, code = evaluate(loc, targets)
        if status is LocationStatus.MATCH:
            matched.append(loc)
        elif status is LocationStatus.UNKNOWN:
            unknown.append(loc)
        else:
            mismatched.append((loc, code))
    if matched:
        return LocationCheck(
            LocationStatus.MATCH,
            tuple(matched),
            ScreenCode.OK,
            "matches " + "; ".join(_describe(m) for m in matched),
        )
    if unknown:
        return LocationCheck(
            LocationStatus.UNKNOWN,
            (),
            ScreenCode.LOCATION_UNKNOWN,
            "location unknown: " + "; ".join(_describe(u) for u in unknown),
        )
    if not mismatched:
        return LocationCheck(
            LocationStatus.UNKNOWN, (), ScreenCode.LOCATION_UNKNOWN, "no location given"
        )
    remote_only = all(code is ScreenCode.REMOTE for _, code in mismatched)
    return LocationCheck(
        LocationStatus.MISMATCH,
        (),
        ScreenCode.REMOTE if remote_only else ScreenCode.LOCATION,
        "not a target location: " + "; ".join(_describe(m) for m, _ in mismatched),
    )


def check_location(
    locations: Sequence[Location],
    *,
    work_mode: WorkMode,
    config: LocationConfig,
    resolver: LocationResolver,
    text: str = "",
) -> LocationCheck:
    """Decide whether a posting's locations match the member's targets (LOC1-LOC5).

    * No cities and no countries configured: any location is allowed (LOC1, Q1).
    * Cities configured: an on-site or hybrid location must be one of them, after alias
      normalisation and metro expansion (LOC1, LOC2); any listed location may match
      (LOC3).
    * Countries only: an on-site location must be in one of them.
    * Remote locations follow ``config.remote`` (LOC4): ``none`` never matches,
      ``anywhere`` always matches, ``in_country`` matches inside the configured countries,
      or the countries of the configured cities when no countries are given.
    * When nothing can be decided, the JD ``text`` is read for locations (LOC5). If it
      says nothing either, a remote job naming no country matches and a state with no
      city matches when one of the member's cities lies in it (:func:`_settle`); what is
      still unknown is ``unknown`` and the caller parks or skips.
    """
    countries = frozenset(config.countries) or resolver.countries_of(config.cities)
    targets = _Targets(resolver.target_cities(config.cities), countries, config.remote)
    normalized: list[Location] = []
    for loc in locations:
        normalized.extend(resolver.normalize(loc))
    if work_mode is WorkMode.REMOTE:
        normalized = [loc.model_copy(update={"remote": True}) for loc in normalized] or [
            Location(raw="(remote)", remote=True)
        ]
    known = [loc for loc in normalized if loc.city or loc.country or loc.remote]
    first = _judge(known, targets)
    if first.status is not LocationStatus.UNKNOWN:
        return first
    inferred = _infer_from_text(known, text, resolver) if text.strip() else []
    second = _judge(inferred, targets) if inferred else first
    if second.status is not LocationStatus.UNKNOWN:
        return LocationCheck(
            second.status,
            second.matched,
            second.code,
            f"{second.detail} (read from the description, LOC5)",
            inferred=True,
        )
    regions = resolver.regions_of(config.cities)
    third = _judge(known, targets, lambda loc, t: _settle(loc, t, regions))
    if third.status is LocationStatus.UNKNOWN:
        return first
    return LocationCheck(
        third.status,
        third.matched,
        third.code,
        f"{third.detail} (nothing narrower in the posting, LOC5)",
    )


def _infer_from_text(
    known: Sequence[Location], text: str, resolver: LocationResolver
) -> list[Location]:
    """Locations from the JD that refine the unknown ones (LOC5)."""
    mentioned = resolver.find_in_text(text)
    countries = {loc.country for loc in known if loc.country}
    remote_known = any(loc.remote for loc in known)
    out: list[Location] = []
    for loc in mentioned:
        if countries and loc.country and loc.country not in countries:
            continue
        if loc.remote and loc.country is None and len(countries) == 1:
            loc = loc.model_copy(update={"country": next(iter(countries))})
        if remote_known and not loc.remote and loc.city:
            continue
        out.append(loc)
    if remote_known and not any(loc.remote for loc in out):
        country = resolver.country_of_text(text)
        if country is not None:
            out.append(Location(raw="(description)", country=country, remote=True))
    return out
