"""The production switch for real sites (SNOOZEHIRE_BROWSER_LIVE, BUILD_REPORT 7.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.app.engine import EngineSettings
from snoozehire.browser.settings import (
    HEADLESS_ENV,
    LIVE_ENV,
    BrowserSettings,
    headless_from_env,
    live_from_env,
)
from snoozehire.contracts.config import RunMode


def test_real_sites_stay_off_by_default() -> None:
    assert BrowserSettings().live is False
    assert live_from_env({}) is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
def test_on_values(value: str) -> None:
    assert live_from_env({LIVE_ENV: value}) is True


@pytest.mark.parametrize("value", ["", "0", "false", "No", "off"])
def test_off_values(value: str) -> None:
    assert live_from_env({LIVE_ENV: value}) is False


@pytest.mark.parametrize("value", ["2", "live", "ture", "maybe"])
def test_unclear_values_are_an_error(value: str) -> None:
    with pytest.raises(ValueError, match=LIVE_ENV):
        live_from_env({LIVE_ENV: value})


@pytest.mark.parametrize("mode", [RunMode.LAPTOP, RunMode.SERVER])
def test_engine_settings_read_the_switch(tmp_path: Path, mode: RunMode) -> None:
    off = EngineSettings.from_env(tmp_path, mode=mode, environ={})
    on = EngineSettings.from_env(tmp_path, mode=mode, environ={LIVE_ENV: "1"})
    assert off.browser.live is False
    assert on.browser.live is True


def test_background_switch() -> None:
    """SNOOZEHIRE_BROWSER_HEADLESS: a visible window unless set (ADR-0005); an unclear
    value is an error, like the live switch."""
    assert BrowserSettings().headless is False
    assert headless_from_env({}) is False
    assert headless_from_env({HEADLESS_ENV: " yes "}) is True
    assert headless_from_env({HEADLESS_ENV: "0"}) is False
    with pytest.raises(ValueError, match=HEADLESS_ENV):
        headless_from_env({HEADLESS_ENV: "hidden"})


def test_engine_settings_read_the_background_switch(tmp_path: Path) -> None:
    shown = EngineSettings.from_env(tmp_path, mode=RunMode.LAPTOP, environ={})
    hidden = EngineSettings.from_env(tmp_path, mode=RunMode.LAPTOP, environ={HEADLESS_ENV: "1"})
    assert shown.browser.headless is False
    assert hidden.browser.headless is True
    assert hidden.browser.live is False  # the two switches are independent
