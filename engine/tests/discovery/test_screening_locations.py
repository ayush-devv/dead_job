"""Location aliases, parsing and matching (LOC1-LOC6)."""

from __future__ import annotations

import pytest

from snoozehire.contracts.config import LocationConfig, RemoteMode
from snoozehire.contracts.jobs import Location, ScreenCode, WorkMode
from snoozehire.screening.locations import (
    LocationResolver,
    LocationStatus,
    LocationTable,
    check_location,
    fold,
)


@pytest.fixture
def resolver() -> LocationResolver:
    return LocationResolver()


def _cities(resolver: LocationResolver, raw: str) -> list[str | None]:
    return [loc.city for loc in resolver.parse(raw)]


# --------------------------------------------------------------------------- table (LOC2)


def test_shipped_table_is_consistent() -> None:
    table = LocationTable.default()
    countries = set(table.data.countries)
    for city in table.data.cities:
        assert city.country is None or city.country in countries, city.name
    names = {fold(c.name) for c in table.data.cities}
    for metro in table.data.metros:
        for member in metro.cities:
            assert fold(member) in names, f"{metro.name} lists unknown city {member}"
    for region in table.data.regions:
        assert region.country in countries, region.name


def test_fold_normalises_punctuation_and_accents() -> None:
    assert fold("Delhi/NCR") == fold("delhi-ncr") == "delhi ncr"
    assert fold("Zürich") == "zurich"


@pytest.mark.parametrize(
    ("alias", "canonical"),
    [
        ("Gurgaon", "Gurugram"),
        ("Gurugram", "Gurugram"),
        ("Bangalore", "Bengaluru"),
        ("Bengaluru", "Bengaluru"),
        ("Hyd", "Hyderabad"),
        ("Secunderabad", "Hyderabad"),
        ("Bombay", "Mumbai"),
        ("Poona", "Pune"),
        ("Greater Bengaluru Area", "Bengaluru"),
    ],
)
def test_aliases_normalise(resolver: LocationResolver, alias: str, canonical: str) -> None:
    assert resolver.canonical_city(alias) == canonical
    assert _cities(resolver, alias) == [canonical]


def test_unknown_city_has_no_canonical_name(resolver: LocationResolver) -> None:
    assert resolver.canonical_city("Springfield") is None


def test_region_label_expands_to_member_cities(resolver: LocationResolver) -> None:
    for label in ("Delhi NCR", "Delhi/NCR", "NCR"):
        cities = set(_cities(resolver, label))
        assert {"New Delhi", "Gurugram", "Noida", "Ghaziabad", "Faridabad"} <= cities
    assert all(loc.country == "IN" for loc in resolver.parse("Delhi NCR"))


def test_extra_aliases_from_config_extend_the_table() -> None:
    cfg = LocationConfig(cities=["Pune"], extra_aliases={"Pune": ["Punyanagari"], "Asha Town": []})
    resolver = LocationResolver.from_config(cfg)
    assert resolver.canonical_city("Punyanagari") == "Pune"
    assert resolver.canonical_city("Asha Town") == "Asha Town"


def test_extra_alias_on_a_metro() -> None:
    resolver = LocationResolver(extra_aliases={"Delhi NCR": ["Dilli"]})
    assert "Gurugram" in _cities(resolver, "Dilli")


# --------------------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Gurgaon, Haryana, India", [("Gurugram", "IN", False)]),
        ("Pune, Maharashtra, India (Hybrid)", [("Pune", "IN", False)]),
        # LinkedIn's administrative areas (seen live: "Division" skipped 30 jobs a day).
        ("Pune District, Maharashtra, India", [("Pune", "IN", False)]),
        ("Pune Division, Maharashtra, India", [("Pune", "IN", False)]),
        ("Bangalore Urban, Karnataka, India", [("Bengaluru", "IN", False)]),
        # Seen live too: "Pune City" (10 jobs) and "Bengaluru East" (2).
        ("Pune City, Maharashtra, India", [("Pune", "IN", False)]),
        ("Bengaluru East, Karnataka, India", [("Bengaluru", "IN", False)]),
        ("India (Remote)", [(None, "IN", True)]),
        ("Remote - India", [(None, "IN", True)]),
        ("Remote within India", [(None, "IN", True)]),
        ("Remote", [(None, None, True)]),
        ("Remote, US", [(None, "US", True)]),
        ("Austin, TX", [("Austin", "US", False)]),
        ("Indianapolis, IN", [("Indianapolis", "US", False)]),
        ("Hyderabad, IN", [("Hyderabad", "IN", False)]),
        ("Cambridge, MA", [("Cambridge", "US", False)]),
        ("Cambridge, UK", [("Cambridge", "GB", False)]),
        ("Toronto, ON, Canada", [("Toronto", "CA", False)]),
        ("Springfield, IL", [("Springfield", "US", False)]),
        ("India", [(None, "IN", False)]),
    ],
)
def test_parse_single_locations(
    resolver: LocationResolver, raw: str, expected: list[tuple[str | None, str | None, bool]]
) -> None:
    assert [(loc.city, loc.country, loc.remote) for loc in resolver.parse(raw)] == expected


@pytest.mark.parametrize(
    "raw",
    [
        "Pune / Hyderabad",
        "Pune/Hyderabad",
        "Pune; Hyderabad",
        "Pune or Hyderabad",
        "Pune, Hyderabad",
        "Pune, Maharashtra, India; Hyderabad, Telangana, India",
    ],
)
def test_parse_lists_of_locations(resolver: LocationResolver, raw: str) -> None:
    assert _cities(resolver, raw) == ["Pune", "Hyderabad"]


def test_parse_keeps_raw_text(resolver: LocationResolver) -> None:
    (loc,) = resolver.parse("Gurgaon, Haryana")
    assert loc.raw == "Gurgaon, Haryana"
    assert loc.region == "Haryana"


def test_default_country_fills_gaps(resolver: LocationResolver) -> None:
    (loc,) = resolver.parse("Remote", default_country="IN")
    assert (loc.country, loc.remote) == ("IN", True)


def test_empty_text_parses_to_nothing(resolver: LocationResolver) -> None:
    assert resolver.parse("   ") == []


def test_normalize_keeps_source_fields(resolver: LocationResolver) -> None:
    out = resolver.normalize(Location(raw="Gurgaon", city="Gurgaon", country="IN"))
    assert [(loc.city, loc.country, loc.raw) for loc in out] == [("Gurugram", "IN", "Gurgaon")]
    assert resolver.normalize(Location(raw="", remote=True))[0].remote


def test_find_in_text(resolver: LocationResolver) -> None:
    found = resolver.find_in_text("A fully remote team across India. Offices in Pune and Hyd.")
    assert ("Pune", "IN", False) in [(f.city, f.country, f.remote) for f in found]
    assert (None, "IN", True) in [(f.city, f.country, f.remote) for f in found]
    # "Hyd" is too short to trust in free text.
    assert "Hyderabad" not in [f.city for f in found]


# --------------------------------------------------------------------------- matching


def _check(
    raw: list[str],
    cfg: LocationConfig,
    *,
    work_mode: WorkMode = WorkMode.UNKNOWN,
    text: str = "",
) -> tuple[LocationStatus, ScreenCode | None]:
    result = check_location(
        [Location(raw=r) for r in raw],
        work_mode=work_mode,
        config=cfg,
        resolver=LocationResolver.from_config(cfg),
        text=text,
    )
    return result.status, result.code


PUNE_HYD = LocationConfig(cities=["Pune", "Hyderabad", "Gurugram"])


def test_loc1_only_listed_cities_match() -> None:
    assert _check(["Pune, India"], PUNE_HYD)[0] is LocationStatus.MATCH
    assert _check(["Mumbai, India"], PUNE_HYD) == (LocationStatus.MISMATCH, ScreenCode.LOCATION)


def test_loc1_no_list_allows_any_location() -> None:
    assert _check(["Springfield, IL"], LocationConfig())[0] is LocationStatus.MATCH


def test_loc2_aliases_match_targets() -> None:
    assert _check(["Gurgaon, Haryana"], PUNE_HYD)[0] is LocationStatus.MATCH
    assert _check(["Secunderabad"], PUNE_HYD)[0] is LocationStatus.MATCH


def test_loc2_region_label_matches_a_member_city() -> None:
    assert _check(["Delhi NCR"], PUNE_HYD)[0] is LocationStatus.MATCH
    target_ncr = LocationConfig(cities=["Delhi NCR"])
    assert _check(["Noida, Uttar Pradesh"], target_ncr)[0] is LocationStatus.MATCH


def test_loc3_any_listed_location_matches() -> None:
    assert _check(["Mumbai, India", "Hyderabad, India"], PUNE_HYD)[0] is LocationStatus.MATCH
    assert _check(["Mumbai / Pune"], PUNE_HYD)[0] is LocationStatus.MATCH


def test_loc4_remote_in_country_uses_countries_of_listed_cities() -> None:
    assert _check(["India (Remote)"], PUNE_HYD)[0] is LocationStatus.MATCH
    assert _check(["Remote, US"], PUNE_HYD) == (LocationStatus.MISMATCH, ScreenCode.REMOTE)


def test_loc4_remote_modes() -> None:
    anywhere = LocationConfig(cities=["Pune"], remote=RemoteMode.ANYWHERE)
    none = LocationConfig(cities=["Pune"], remote=RemoteMode.NONE)
    assert _check(["Remote, US"], anywhere)[0] is LocationStatus.MATCH
    assert _check(["India (Remote)"], none) == (LocationStatus.MISMATCH, ScreenCode.REMOTE)
    # Remote "none" still allows the on-site city in the same posting (LOC3).
    assert _check(["India (Remote)", "Pune, India"], none)[0] is LocationStatus.MATCH


def test_loc4_work_mode_remote_marks_locations_remote() -> None:
    status, code = _check(["Bengaluru, India"], PUNE_HYD, work_mode=WorkMode.REMOTE)
    assert status is LocationStatus.MATCH, code


def test_countries_only_targets() -> None:
    india = LocationConfig(countries=["IN"])
    assert _check(["Kochi, Kerala"], india)[0] is LocationStatus.MATCH
    assert _check(["Berlin, Germany"], india) == (LocationStatus.MISMATCH, ScreenCode.LOCATION)


def test_loc5_unknown_location_is_unknown() -> None:
    assert _check([], PUNE_HYD) == (LocationStatus.UNKNOWN, ScreenCode.LOCATION_UNKNOWN)
    assert _check(["India"], PUNE_HYD)[0] is LocationStatus.UNKNOWN


def test_loc5_remote_without_a_country_matches() -> None:
    """Seen live: a "Remote" job naming no country sat parked as location unknown."""
    assert _check(["Remote"], PUNE_HYD) == (LocationStatus.MATCH, ScreenCode.OK)
    assert _check([], PUNE_HYD, work_mode=WorkMode.REMOTE)[0] is LocationStatus.MATCH
    # The description still decides first: a remote job in another country does not.
    assert _check(["Remote"], PUNE_HYD, text="This role is remote within the United States.") == (
        LocationStatus.MISMATCH,
        ScreenCode.REMOTE,
    )
    none = LocationConfig(cities=["Pune"], remote=RemoteMode.NONE)
    assert _check(["Remote"], none) == (LocationStatus.MISMATCH, ScreenCode.REMOTE)


def test_loc5_state_without_a_city_matches_when_a_target_city_is_in_it() -> None:
    """Seen live: "Maharashtra, India (On-site)" (no city) parked though Pune is in it."""
    result = check_location(
        [Location(raw="Maharashtra, India (On-site)", region="Maharashtra", country="IN")],
        work_mode=WorkMode.UNKNOWN,
        config=PUNE_HYD,
        resolver=LocationResolver(),
        text="Location: Onsite/Remote",
    )
    assert result.status is LocationStatus.MATCH
    assert "Maharashtra" in result.detail
    assert _check(["Maharashtra, India"], PUNE_HYD)[0] is LocationStatus.MATCH
    assert _check(["Tamil Nadu, India"], PUNE_HYD) == (
        LocationStatus.MISMATCH,
        ScreenCode.LOCATION,
    )
    # A city named in the description still decides first (LOC5).
    assert _check(["Maharashtra, India"], PUNE_HYD, text="Join our Mumbai team.")[0] is (
        LocationStatus.MISMATCH
    )


def test_loc5_location_is_read_from_the_description() -> None:
    result = check_location(
        [],
        work_mode=WorkMode.UNKNOWN,
        config=PUNE_HYD,
        resolver=LocationResolver(),
        text="This role sits in our Pune office.",
    )
    assert result.status is LocationStatus.MATCH
    assert result.inferred
    assert "LOC5" in result.detail


def test_loc5_country_only_refined_by_description() -> None:
    status, _ = _check(["India"], PUNE_HYD, text="You will join the Hyderabad engineering hub.")
    assert status is LocationStatus.MATCH
    status, _ = _check(["India"], PUNE_HYD, text="You will join the Mumbai team.")
    assert status is LocationStatus.MISMATCH


def test_loc5_remote_country_read_from_description() -> None:
    status, _ = _check(["Remote"], PUNE_HYD, text="This position is remote within India.")
    assert status is LocationStatus.MATCH


def test_loc6_out_of_area_results_are_rejected() -> None:
    """Sources leak results; every posting is re-checked whatever the query was."""
    leaked = ["Chennai, Tamil Nadu, India"]
    assert _check(leaked, PUNE_HYD)[0] is LocationStatus.MISMATCH
