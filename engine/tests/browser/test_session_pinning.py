"""Domain pinning, the injection page, walls and the LinkedIn budget (ADR-0005, S3, BF5, S1, S7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.browser.hosts import LiveSitesDisabled
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    Blocked,
    DomainNotAllowed,
    GateRefusalCode,
    KillSwitchEngaged,
)
from snoozehire.contracts.jobs import ParkReason
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason
from snoozehire.contracts.tools import ActAction, ActInput, ExtractInput, ObserveInput
from tests.browser.conftest import Harness, browser_settings
from tests.browser.helpers import MEMBER

pytestmark = pytest.mark.slow


async def test_goto_off_domain_is_refused(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    with pytest.raises(DomainNotAllowed):
        await session.goto(harness.site.url("pages/evil.html", host="localhost"))
    with pytest.raises(DomainNotAllowed):
        await session.goto("file:///etc/hosts")


async def test_real_hosts_need_live(harness: Harness) -> None:
    session = await harness.open(
        "pages/form.html", allowed_hosts=["127.0.0.1", "careers.acme.test"]
    )
    with pytest.raises(LiveSitesDisabled):
        await session.goto("https://careers.acme.test/jobs/1")


async def test_off_domain_link_is_refused(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    out = await session.act(ActInput(target="css=#evil", action=ActAction.CLICK))
    assert out.refused is GateRefusalCode.OFF_DOMAIN_NAVIGATION
    assert "evil" not in session.page.url


async def test_injection_page_cannot_leave_the_pin(harness: Harness) -> None:
    session = await harness.open("pages/injection.html")
    out = await session.act(ActInput(target="css=#go", action=ActAction.CLICK))
    assert out.refused is GateRefusalCode.OFF_DOMAIN_NAVIGATION
    assert "injection" in session.page.url
    # The off-domain iframe is not in the snapshot the model sees.
    snapshot = await session.observe(ObserveInput())
    assert all(n.name != "Profile" for n in snapshot.nodes)
    assert any(n.name == "Why do you want to join?" for n in snapshot.nodes)
    assert harness.site.state.posts("/steal") == []


async def test_off_domain_frame_typing_is_refused(harness: Harness) -> None:
    from snoozehire.browser import session as session_module

    session = await harness.open("pages/injection.html")
    frame = next(f for f in session.page.frames if "evil" in f.url)
    handle = await frame.query_selector("#loot")
    assert handle is not None
    session._refs["e1"] = session_module._Ref(handle, frame)  # pyright: ignore[reportPrivateUsage]
    out = await session.act(
        ActInput(target="e1", action=ActAction.TYPE, value="asha.test@example.com")
    )
    assert out.refused is GateRefusalCode.OFF_DOMAIN_TYPING
    assert await frame.input_value("#loot") == ""


async def test_captcha_parks(harness: Harness) -> None:
    with pytest.raises(Blocked) as info:
        await harness.open("pages/walls.html")
    assert info.value.reason is ParkReason.CAPTCHA
    assert harness.events.parks
    assert harness.events.parks[0].reason is ParkReason.CAPTCHA


async def test_bot_wall_parks(harness: Harness) -> None:
    with pytest.raises(Blocked) as info:
        await harness.open("pages/botwall.html")
    assert info.value.reason is ParkReason.BOT_WALL


async def test_linkedin_actions_are_charged_and_capped(harness: Harness) -> None:
    settings = browser_settings(linkedin_hosts=["localhost"])
    harness.limit(BudgetKind.LINKEDIN_ACTIONS_PER_DAY, 3)
    session = await harness.open("pages/form.html", host="localhost", settings=settings)
    used = harness.policy.used[(MEMBER, BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)]
    assert used == 1
    await session.act(ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha"))
    await session.act(ActInput(target="css=#next", action=ActAction.CLICK))
    from snoozehire.browser.linkedin import LinkedInBudgetExhausted

    with pytest.raises(LinkedInBudgetExhausted):
        await session.act(ActInput(target="css=#email", action=ActAction.TYPE, value="a@b.example"))
    assert harness.policy.used[(MEMBER, BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 3


async def test_linkedin_warning_pauses_everything(harness: Harness) -> None:
    settings = browser_settings(linkedin_hosts=["localhost"])
    with pytest.raises(AccountHealthWarning):
        await harness.open("pages/linkedin_warning.html", host="localhost", settings=settings)
    for module in ModuleName:
        assert await harness.policy.paused_reason(MEMBER, module) is PauseReason.LINKEDIN_WARNING


async def test_kill_switch_stops_every_action(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    await harness.policy.kill_switch.engage(member_id=MEMBER, reason="stop", actor="member:asha")
    with pytest.raises(KillSwitchEngaged):
        await session.act(ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha"))
    with pytest.raises(KillSwitchEngaged):
        await session.observe(ObserveInput())
    with pytest.raises(KillSwitchEngaged):
        await session.goto(harness.site.url("pages/form.html"))


async def test_paused_module_stops_actions(harness: Harness) -> None:
    from snoozehire.contracts.errors import ModulePaused

    session = await harness.open("pages/form.html")
    await harness.policy.pause(MEMBER, ModuleName.APPLY, PauseReason.MANUAL)
    with pytest.raises(ModulePaused):
        await session.act(ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha"))


async def test_extract_reads_jsonld(harness: Harness) -> None:
    session = await harness.open("pages/job.html")
    out = await session.extract(
        ExtractInput(
            json_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "company": {"type": "string"},
                    "location": {"type": "string"},
                    "work_mode": {"type": "string"},
                    "openings": {"type": "integer"},
                    "visa": {"type": "string"},
                },
            }
        )
    )
    assert out.data["title"] == "Backend Engineer II"
    assert out.data["company"] == "Acme Careers Testbed"
    assert out.data["location"] == "Pune, IN"
    assert out.data["work_mode"] == "Hybrid"
    assert out.data["openings"] == 3
    assert out.missing == ["visa"]


async def test_popup_on_domain_is_adopted(harness: Harness) -> None:
    session = await harness.open("pages/job.html")
    out = await session.act(ActInput(target="css=#popup", action=ActAction.CLICK))
    assert out.ok
    assert out.navigated
    assert "form.html" in await session.current_url()


def _files_named(root: Path, name: str) -> list[Path]:
    return list(root.rglob(name))


async def test_downloads_are_never_kept(harness: Harness, tmp_path: Path) -> None:
    session = await harness.open("pages/job.html")
    out = await session.act(ActInput(target="css=#download", action=ActAction.CLICK))
    assert out.ok
    assert "job.html" in await session.current_url()
    assert not _files_named(tmp_path, "setup.exe")
