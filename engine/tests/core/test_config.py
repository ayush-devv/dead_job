"""Config loading, validation, providers and the page suggestion (G1, G2, A2)."""

from __future__ import annotations

import os
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from snoozehire.config import (
    FileConfigProvider,
    StaticConfigProvider,
    config_path,
    database_url_for,
    dump_config,
    load_config,
    member_dir,
    member_slug,
    member_zone,
    pages_for,
    parse_config_text,
    suggest_pages,
)
from snoozehire.contracts.config import (
    CapsConfig,
    ConfigProvider,
    RunMode,
    RunWindow,
    SearchConfig,
    SnoozeHireConfig,
    StorageConfig,
)
from snoozehire.contracts.errors import ConfigError

ASHA_YAML = """\
member_id: asha
timezone: Asia/Kolkata
locations:
  cities: [Pune, Hyderabad]
  countries: [IN, NO]
run_window:
  start: 22:00
  end: 06:00
  timezone: Asia/Kolkata
searches:
  - name: backend
    keywords: [python, backend]
  - name: platform
    keywords: [platform engineer]
    pages: 2
caps:
  applications_per_day: 20
"""


def _issues(exc: pytest.ExceptionInfo[ConfigError]) -> str:
    return "\n".join(exc.value.issues)


# --------------------------------------------------------------------------- loading


def test_empty_document_gives_defaults() -> None:
    config = parse_config_text("", member_id="asha")
    assert config == SnoozeHireConfig(member_id="asha")


def test_full_config_parses_with_friendly_scalars() -> None:
    config = parse_config_text(ASHA_YAML)
    assert config.member_id == "asha"
    assert config.locations.countries == ["IN", "NO"]  # NO is Norway, not False
    assert config.run_window is not None
    assert (config.run_window.start, config.run_window.end) == (time(22, 0), time(6, 0))
    assert config.caps.applications_per_day == 20


def test_yaml_syntax_error_has_a_line_number() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config_text("caps:\n  applications_per_day: [1, 2\n", source="config.yaml")
    assert "config.yaml: line" in _issues(exc)


def test_top_level_must_be_a_mapping() -> None:
    with pytest.raises(ConfigError, match="mapping"):
        parse_config_text("- just\n- a list\n")


def test_unknown_key_is_reported_with_its_path() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config_text("caps:\n  aplications_per_day: 5\n", source="config.yaml")
    assert "config.yaml: caps.aplications_per_day: unknown key" in _issues(exc)


def test_every_problem_is_listed() -> None:
    text = "caps:\n  applications_per_day: 500\nnotify:\n  digest_hour: 30\n"
    with pytest.raises(ConfigError) as exc:
        parse_config_text(text, source="config.yaml")
    issues = exc.value.issues
    assert len(issues) == 2
    assert any("caps.applications_per_day" in i and "500" in i for i in issues)
    assert any("notify.digest_hour" in i for i in issues)
    assert "2 problems" in str(exc.value)


def test_duplicate_keys_are_an_error() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config_text("dry_run: false\ndry_run: true\n")
    assert "appears twice" in _issues(exc)


def test_member_id_must_match_the_requesting_member() -> None:
    with pytest.raises(ConfigError, match="belongs to member 'asha'"):
        parse_config_text(ASHA_YAML, member_id="bob")


def test_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_dump_round_trips(tmp_path: Path) -> None:
    config = parse_config_text(ASHA_YAML).model_copy(
        update={"storage": StorageConfig(data_dir=tmp_path)}
    )
    again = parse_config_text(dump_config(config))
    assert again == config
    minimal = dump_config(SnoozeHireConfig(member_id="asha"), exclude_defaults=True)
    assert parse_config_text(minimal) == SnoozeHireConfig(member_id="asha")


# --------------------------------------------------------------------------- providers


def test_laptop_provider_defaults_then_reloads_on_change(tmp_path: Path) -> None:
    provider = FileConfigProvider(tmp_path)
    assert isinstance(provider, ConfigProvider)
    assert provider.get("asha") == SnoozeHireConfig(member_id="asha")
    path = provider.path_for("asha")
    path.write_text(ASHA_YAML, encoding="utf-8")
    first = provider.get("asha")
    assert first.caps.applications_per_day == 20
    assert provider.get("asha") is first  # unchanged file -> cached
    path.write_text(ASHA_YAML.replace("applications_per_day: 20", "applications_per_day: 7"))
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert provider.get("asha").caps.applications_per_day == 7  # G2: next run sees it


def test_server_provider_refuses_unknown_members(tmp_path: Path) -> None:
    provider = FileConfigProvider(tmp_path, mode=RunMode.SERVER)
    with pytest.raises(ConfigError, match="no config for member 'bob'"):
        provider.get("bob")
    saved = provider.save(SnoozeHireConfig(member_id="team:asha", timezone="UTC"))
    assert saved == member_dir(tmp_path, "team:asha") / "config.yaml"
    assert provider.get("team:asha").timezone == "UTC"


def test_provider_reports_invalid_files(tmp_path: Path) -> None:
    provider = FileConfigProvider(tmp_path)
    provider.path_for("asha").write_text("caps:\n  emails_per_day: -1\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        provider.get("asha")
    assert "caps.emails_per_day" in _issues(exc)


def test_static_provider() -> None:
    provider = StaticConfigProvider([SnoozeHireConfig(member_id="asha")])
    assert isinstance(provider, ConfigProvider)
    assert provider.get("asha").member_id == "asha"
    with pytest.raises(ConfigError):
        provider.get("bob")


# --------------------------------------------------------------------------- pages (A2)


def _with_searches(n: int, cap: int = 25, **search: object) -> SnoozeHireConfig:
    searches = [
        SearchConfig.model_validate({"name": f"s{i}", "keywords": ["python"], **search})
        for i in range(n)
    ]
    return SnoozeHireConfig(caps=CapsConfig(applications_per_day=cap), searches=searches)


def test_default_caps_suggest_five_pages() -> None:
    """sizing.md section 1: 25 / (25 x 0.6 x 0.38) -> about 110 listings, 5 pages."""
    suggestion = suggest_pages(SnoozeHireConfig())
    assert (suggestion.total_pages, suggestion.per_search, suggestion.listings_needed) == (
        5,
        5,
        110,
    )
    assert "110 listings" in suggestion.explain()


def test_pages_spread_over_searches_and_explicit_value_wins() -> None:
    config = _with_searches(2)
    assert suggest_pages(config).per_search == 3
    assert pages_for(config, config.searches[0]) == 3
    pinned = SearchConfig(name="pinned", keywords=["go"], pages=9)
    assert pages_for(config, pinned) == 9


def test_zero_cap_needs_no_pages() -> None:
    suggestion = suggest_pages(_with_searches(1, cap=0))
    assert (suggestion.total_pages, suggestion.per_search) == (0, 0)
    assert "cap is 0" in suggestion.explain()


def test_disabled_searches_are_not_counted_and_pages_are_capped() -> None:
    config = _with_searches(3, cap=200, enabled=False)
    suggestion = suggest_pages(config)
    assert suggestion.searches == 1
    assert suggestion.per_search <= 40


def test_bad_rates_are_rejected() -> None:
    with pytest.raises(ValueError, match="rates"):
        suggest_pages(SnoozeHireConfig(), new_rate=0)


# --------------------------------------------------------------------------- paths


def test_member_slug_is_file_name_safe() -> None:
    assert member_slug("asha") == "asha"
    assert member_slug("team:asha") == "team%3Aasha"
    assert member_slug("con") == "con_"


def test_paths_and_database_url(tmp_path: Path) -> None:
    assert config_path(tmp_path, "local") == tmp_path / "config.yaml"
    assert config_path(tmp_path, "asha", RunMode.SERVER) == tmp_path / "members/asha/config.yaml"
    config = SnoozeHireConfig(storage=StorageConfig(data_dir=tmp_path))
    url = database_url_for(config)
    assert url.startswith("sqlite+aiosqlite:///")
    assert url.endswith("/snoozehire.db")
    explicit = SnoozeHireConfig(storage=StorageConfig(database_url="postgresql://db/sh"))
    assert database_url_for(explicit) == "postgresql://db/sh"


def test_member_zone() -> None:
    assert member_zone(SnoozeHireConfig(timezone="Asia/Kolkata")) == ZoneInfo("Asia/Kolkata")
    assert isinstance(member_zone(SnoozeHireConfig()), ZoneInfo)
    window = RunWindow(start=time(22), end=time(6), timezone="Asia/Kolkata")
    assert window.timezone == "Asia/Kolkata"
