"""Hidden file inputs and their visible triggers (faults seen live in December 2026).

* Avature keeps the resume input in a hidden field; its visible "From Device" / "From
  Computer" trigger sets the page's upload mode and shows the step's Continue. Files
  set on the hidden input alone left Continue hidden (one site) or posted "upload
  later", so the step came back (another). An upload now goes through the trigger.
* A drop zone's input had no name at all, so the model saw a nameless file node; its
  "Upload resume" button, clicked, opened the system's file dialog and nothing more.
"""

from __future__ import annotations

import pytest

from snoozehire.contracts.tools import ActAction, ActInput, ObserveInput, UploadArtifact
from tests.browser.conftest import Harness

pytestmark = pytest.mark.slow


def _upload(target: str) -> ActInput:
    return ActInput(target=target, action=ActAction.UPLOAD, artifact=UploadArtifact.RESUME)


async def test_an_upload_to_a_hidden_input_goes_through_its_trigger(harness: Harness) -> None:
    session = await harness.open("pages/upload_trigger.html")
    before = {n.name for n in (await session.observe(ObserveInput())).nodes}
    assert "From Device" in before
    assert "Continue" not in before  # hidden with the file field until the trigger runs
    out = await session.act(_upload("css=#resumeFile"))
    assert out.ok, out
    page = session.page
    assert await page.eval_on_selector("#resumeFile", "e => e.files.length") == 1
    assert await page.input_value("#mode") == "file"
    assert await page.is_visible("#continue")
    assert await page.text_content("#fileName") == "asha_test_resume.pdf"
    after = {n.name for n in (await session.observe(ObserveInput())).nodes}
    assert "Continue" in after


async def test_a_trigger_that_only_reveals_the_field_still_gets_the_file(
    harness: Harness,
) -> None:
    session = await harness.open("pages/upload_reveal.html")
    nodes = (await session.observe(ObserveInput())).nodes
    trigger = [n for n in nodes if n.name == "From Computer"]
    assert trigger, "an href-less anchor with a tabindex is a control"
    assert trigger[0].role == "button"
    out = await session.act(_upload("css=#resumeFile"))
    assert out.ok, out
    page = session.page
    assert await page.eval_on_selector("#resumeFile", "e => e.files.length") == 1
    assert await page.input_value("#radio") == "file"


async def test_a_nameless_drop_zone_input_is_named_by_its_button(harness: Harness) -> None:
    session = await harness.open("pages/upload_dropzone.html")
    nodes = (await session.observe(ObserveInput())).nodes
    files = [n for n in nodes if n.role == "file"]
    assert [n.name for n in files] == ["Upload resume", "file upload"]
    out = await session.act(_upload(files[0].ref))
    assert out.ok, out
    page = session.page
    assert await page.eval_on_selector("#drop", "e => e.files.length") == 1
    assert await page.text_content("#status") == "Reading your resume..."


async def test_a_hidden_input_with_no_trigger_takes_the_file_directly(harness: Harness) -> None:
    session = await harness.open("pages/upload_dropzone.html")
    out = await session.act(_upload("css=#bare"))
    assert out.ok, out
    page = session.page
    assert await page.eval_on_selector("#bare", "e => e.files.length") == 1
    assert await page.eval_on_selector("#drop", "e => e.files.length") == 0
    assert await page.text_content("#status") == ""  # the drop zone's button never ran


async def test_a_submit_beside_a_hidden_input_is_never_pressed_as_its_trigger(
    harness: Harness,
) -> None:
    harness.site.state.post_routes["/resume-submit"] = "/pages/thanks.html"
    session = await harness.open("pages/upload_submit_near.html")
    out = await session.act(_upload("css=#resume"))
    assert out.ok, out
    assert await session.page.eval_on_selector("#resume", "e => e.files.length") == 1
    assert harness.site.state.posts("/resume-submit") == []
    assert session.submit_status is None


async def test_a_click_that_opens_a_file_picker_says_to_upload(harness: Harness) -> None:
    session = await harness.open("pages/upload_dropzone.html")
    out = await session.act(ActInput(target="css=#pick", action=ActAction.CLICK))
    assert out.ok, out
    assert "file picker" in out.detail
    assert "upload" in out.detail
    assert await session.page.eval_on_selector("#drop", "e => e.files.length") == 0
    picked = await session.act(_upload("css=#pick"))
    assert picked.ok, picked
    assert "file picker" not in picked.detail
    assert await session.page.eval_on_selector("#drop", "e => e.files.length") == 1
