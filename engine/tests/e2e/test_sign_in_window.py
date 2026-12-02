"""The laptop sign-in window (TM4): the console's "Open the sign-in browser" opens the
member's own SnoozeHire profile at the sign-in page; it was never wired before, so a
laptop member had no way to sign in to LinkedIn for the engine.

Headless here, with a local page standing in for LinkedIn: nothing leaves loopback.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from snoozehire.app.console import build_console
from snoozehire.app.sign_in import LocalSignInLauncher
from snoozehire.browser.runtime import BrowserRuntime, default_profile_dir
from snoozehire.browser.settings import BrowserSettings
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from tests.browser.helpers import FixtureServer
from tests.mail.fakes import MemorySecretStore

pytestmark = [pytest.mark.e2e, pytest.mark.slow, pytest.mark.usefixtures("_chromium")]


@pytest.fixture
def site() -> Iterator[FixtureServer]:
    server = FixtureServer().start()
    try:
        yield server
    finally:
        server.stop()


def _laptop(data_dir: Path) -> ConsoleSettings:
    return ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr("sign-in-window-session-secret-0123456789"),
        laptop_token=SecretStr("sign-in-window-laptop-token-0123456789"),
        laptop_member_id="local",
    )


async def test_a_window_sized_browser_has_no_fixed_page_size(tmp_path: Path) -> None:
    # Playwright's fixed 1280x720 page cut off the buttons of LinkedIn's sign-in check.
    settings = BrowserSettings(headless=True)
    async with BrowserRuntime(
        settings, member_id="local", data_dir=tmp_path, window_sized=True
    ) as runtime:
        page = await runtime.context.new_page()
        assert page.viewport_size is None  # the page follows the window
    async with BrowserRuntime(settings, member_id="other", data_dir=tmp_path) as runtime:
        page = await runtime.context.new_page()
        assert page.viewport_size == {"width": 1280, "height": 720}  # engine runs: unchanged


async def test_the_console_wires_a_sign_in_window_on_a_laptop(tmp_path: Path) -> None:
    console = build_console(_laptop(tmp_path / "data"), secrets=MemorySecretStore())
    try:
        assert isinstance(console.deps.sign_in, LocalSignInLauncher)
    finally:
        await console.engine.close()


async def test_the_window_opens_the_members_profile_once_and_closes(
    tmp_path: Path, site: FixtureServer
) -> None:
    data_dir = tmp_path / "data"
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    launcher = LocalSignInLauncher(
        console.engine,
        urls={"linkedin": site.url("portals/workday/job.html")},
        headless=True,
        max_open_seconds=2,
    )
    try:
        message = await launcher.open_sign_in("local", "linkedin")
        assert "window opened" in message
        assert launcher.is_open("local")
        assert default_profile_dir(data_dir, "local").is_dir()  # the engine's own profile
        assert "already open" in await launcher.open_sign_in("local", "linkedin")
        assert "not supported" in await launcher.open_sign_in("local", "elsewhere")

        for _ in range(60):  # the time limit closes the browser
            if not launcher.is_open("local"):
                break
            await asyncio.sleep(0.1)
        assert not launcher.is_open("local")

        # Closed, it opens again (the profile lock was released).
        assert "window opened" in await launcher.open_sign_in("local", "linkedin")
    finally:
        await launcher.close_all()
        await console.engine.close()
    assert not launcher.is_open("local")


async def test_the_engines_idle_browser_gives_the_profile_to_the_sign_in_window(
    tmp_path: Path, site: FixtureServer
) -> None:
    """Seen live: a scheduled module's read left the engine's headless browser running on
    the member's profile, and the sign-in window could not start (one browser per
    profile). An idle engine browser is stopped first; it starts again on next use."""
    data_dir = tmp_path / "data"
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    launcher = LocalSignInLauncher(
        console.engine,
        urls={"naukri": site.url("portals/workday/job.html")},
        headless=True,
        max_open_seconds=1,
    )
    try:
        await console.engine.sessions.runtime("local")  # the engine's browser, idle
        assert "window opened" in await launcher.open_sign_in("local", "naukri")
    finally:
        await launcher.close_all()
        await console.engine.close()
