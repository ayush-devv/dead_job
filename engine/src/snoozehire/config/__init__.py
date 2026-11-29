"""Config loader and validation, page-count suggestion (G1, G2, A2).

* :func:`load_config` / :func:`parse_config_text`: YAML -> validated
  :class:`~snoozehire.contracts.config.SnoozeHireConfig` with readable errors.
* :class:`FileConfigProvider`: the per-member :class:`ConfigProvider`; edits apply on
  the next run.
* :func:`suggest_pages` / :func:`pages_for`: the A2 page count from the caps.
* :mod:`.paths`: data directory, member directories, database URL, time zone.

Owned by the core module (docs/build/BUILD_BRIEF.md section 4).
"""

from .loader import dump_config, format_issues, load_config, parse_config_text, validate_config
from .pages import PageSuggestion, pages_for, suggest_pages
from .paths import (
    config_path,
    data_dir_for,
    database_url_for,
    default_data_dir,
    kek_path,
    member_dir,
    member_slug,
    member_zone,
)
from .provider import FileConfigProvider, StaticConfigProvider

__all__ = [
    "FileConfigProvider",
    "PageSuggestion",
    "StaticConfigProvider",
    "config_path",
    "data_dir_for",
    "database_url_for",
    "default_data_dir",
    "dump_config",
    "format_issues",
    "kek_path",
    "load_config",
    "member_dir",
    "member_slug",
    "member_zone",
    "pages_for",
    "parse_config_text",
    "suggest_pages",
    "validate_config",
]
