"""The production switch for real sites (SNOOZEHIRE_BROWSER_LIVE, BUILD_REPORT 7.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.app.engine import EngineSettings
from snoozehire.browser.settings import LIVE_ENV, BrowserSettings, live_from_env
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
