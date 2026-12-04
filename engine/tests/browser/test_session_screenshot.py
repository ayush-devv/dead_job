"""``observe_screenshot`` and ``act`` ``click_at`` on the gated session (S3, SEC1, ADR-0005).

The image must come only from a pinned page, with password and one-time-code fields and
other sites' frames blanked out; ``click_at`` must resolve to an element and then pass
the same Submit gate as an ordinary click.
"""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image

from snoozehire.browser.screenshot import MAX_BYTES, MAX_WIDTH, shrink
from snoozehire.contracts.errors import GateRefusalCode, GateRefused
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    ObserveInput,
    ObserveScreenshotInput,
    ObserveScreenshotOutput,
)
from tests.browser.conftest import Harness

pytestmark = pytest.mark.slow

_MASK_RGB = (255, 0, 255)
"""Playwright's default mask colour."""


def _image(out: ObserveScreenshotOutput) -> Image.Image:
    data = base64.b64decode(out.image_base64)
    assert data.startswith(b"\xff\xd8")  # a JPEG
    assert len(data) <= MAX_BYTES
    image = Image.open(io.BytesIO(data)).convert("RGB")
    assert image.size == (out.width, out.height)
    return image


def _masked(image: Image.Image, x: float, y: float) -> bool:
    pixel = image.getpixel((round(x), round(y)))
    assert isinstance(pixel, tuple)
    return all(abs(int(c) - m) < 60 for c, m in zip(pixel[:3], _MASK_RGB, strict=True))


async def _centre(
    harness: Harness, session: object, selector: str, scale: float
) -> tuple[float, float]:
    from snoozehire.browser.session import GatedSession

    assert isinstance(session, GatedSession)
    box = await session.page.locator(selector).bounding_box()
    assert box is not None
    return (box["x"] + box["width"] / 2) * scale, (box["y"] + box["height"] / 2) * scale


def _scale(out: ObserveScreenshotOutput, viewport_width: int) -> float:
    return out.width / viewport_width


async def test_viewport_screenshot_is_a_small_jpeg(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    out = await session.observe_screenshot(ObserveScreenshotInput())
    image = _image(out)
    assert out.media_type == "image/jpeg"
    assert not out.element
    assert out.width <= MAX_WIDTH
    assert "form.html" in out.url
    assert image.width == out.width
    assert any(t.action == "observe_screenshot" for t in session.trace)


async def test_password_field_is_masked(harness: Harness) -> None:
    session = await harness.open("pages/secrets.html")
    await session.page.fill("#password", "correct-horse-battery")
    out = await session.observe_screenshot(ObserveScreenshotInput())
    image = _image(out)
    width = await session.page.evaluate("() => window.innerWidth")
    x, y = await _centre(harness, session, "#password", _scale(out, int(width)))
    assert _masked(image, x, y)
    # The heading next to it is not masked.
    hx, hy = await _centre(harness, session, "h2", _scale(out, int(width)))
    assert not _masked(image, hx, hy)


async def test_other_site_frame_is_masked(harness: Harness) -> None:
    session = await harness.open("pages/injection.html")
    await session.page.wait_for_function(
        "() => [...document.querySelectorAll('iframe')].some(f => f.src.includes('evil'))"
    )
    out = await session.observe_screenshot(ObserveScreenshotInput())
    image = _image(out)
    width = await session.page.evaluate("() => window.innerWidth")
    x, y = await _centre(harness, session, "#frame", _scale(out, int(width)))
    assert _masked(image, x, y)


async def test_secret_field_inside_a_pinned_frame_is_masked(harness: Harness) -> None:
    session = await harness.open("pages/frame_host.html")
    frame = next(f for f in session.page.frames if "frame_form" in f.url)
    await frame.wait_for_selector("#years")
    session._mask_selectors.add("#years")  # pyright: ignore[reportPrivateUsage]  # took a secret
    out = await session.observe_screenshot(ObserveScreenshotInput())
    image = _image(out)
    box = await frame.locator("#years").bounding_box()
    assert box is not None
    scale = _scale(out, int(await session.page.evaluate("() => window.innerWidth")))
    x = (box["x"] + box["width"] / 2) * scale
    y = (box["y"] + box["height"] / 2) * scale
    assert _masked(image, x, y)


async def test_secret_shown_as_page_text_is_never_captured(harness: Harness) -> None:
    session = await harness.open("pages/secrets.html")
    secret = "correct-horse-battery"
    await session.page.fill("#password", secret)
    session._secret_values.add(secret)  # pyright: ignore[reportPrivateUsage]
    await session.page.click("#leak")  # the hostile page copies it into its text
    with pytest.raises(GateRefused) as info:
        await session.observe_screenshot(ObserveScreenshotInput())
    assert info.value.refusal is GateRefusalCode.GATE_CLOSED


async def test_refused_off_the_pinned_hosts(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    await session.page.goto("about:blank")
    with pytest.raises(GateRefused) as info:
        await session.observe_screenshot(ObserveScreenshotInput())
    assert info.value.refusal is GateRefusalCode.OFF_DOMAIN_NAVIGATION
    assert not any(t.action == "observe_screenshot" for t in session.trace)


async def test_element_screenshot_by_ref(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    snapshot = await session.observe(ObserveInput())
    ref = snapshot.nodes[0].ref
    whole = await session.observe_screenshot(ObserveScreenshotInput())
    part = await session.observe_screenshot(ObserveScreenshotInput(target=ref))
    _image(part)
    assert part.element
    assert part.width * part.height < whole.width * whole.height
    with pytest.raises(GateRefused):
        await session.observe_screenshot(ObserveScreenshotInput(target="e9999"))


def test_shrink_downscales_wide_captures() -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (2560, 1440), (200, 30, 30)).save(buffer, format="PNG")
    shot = shrink(buffer.getvalue())
    assert shot.width == MAX_WIDTH
    assert shot.scale == pytest.approx(0.5)
    assert len(shot.data) <= MAX_BYTES


# ------------------------------------------------------------------ click_at


async def _shot_point(
    harness: Harness, session: object, selector: str
) -> tuple[ObserveScreenshotOutput, int, int]:
    from snoozehire.browser.session import GatedSession

    assert isinstance(session, GatedSession)
    out = await session.observe_screenshot(ObserveScreenshotInput())
    width = int(await session.page.evaluate("() => window.innerWidth"))
    x, y = await _centre(harness, session, selector, _scale(out, width))
    return out, round(x), round(y)


async def test_click_at_picks_a_date_the_snapshot_cannot_name(harness: Harness) -> None:
    session = await harness.open("pages/date_picker.html")
    _, x, y = await _shot_point(harness, session, "#day-14")
    out = await session.act(ActInput(action=ActAction.CLICK_AT, x=x, y=y))
    assert out.ok, out.detail
    assert await session.page.input_value("#dob") == "1990-02-14"


async def test_click_at_on_submit_is_refused_like_a_click(harness: Harness) -> None:
    session = await harness.open("pages/date_picker.html")
    _, x, y = await _shot_point(harness, session, "#submit")
    out = await session.act(ActInput(action=ActAction.CLICK_AT, x=x, y=y))
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    assert harness.site.state.posts("/submit") == []
    assert "date_picker" in session.page.url


async def test_click_at_needs_a_screenshot_of_this_page(harness: Harness) -> None:
    session = await harness.open("pages/date_picker.html")
    out = await session.act(ActInput(action=ActAction.CLICK_AT, x=10, y=10))
    assert out.refused is GateRefusalCode.UNKNOWN_TARGET
    assert "observe_screenshot" in out.detail


async def test_click_at_outside_the_page_is_refused(harness: Harness) -> None:
    session = await harness.open("pages/date_picker.html")
    await session.observe_screenshot(ObserveScreenshotInput())
    out = await session.act(ActInput(action=ActAction.CLICK_AT, x=9999, y=9999))
    assert out.refused is GateRefusalCode.UNKNOWN_TARGET


def test_click_at_arguments_are_validated() -> None:
    with pytest.raises(ValueError, match="click_at"):
        ActInput(action=ActAction.CLICK_AT, target="e1", x=1, y=1)
    with pytest.raises(ValueError, match="click_at"):
        ActInput(action=ActAction.CLICK_AT, x=1)
    with pytest.raises(ValueError, match="needs a target"):
        ActInput(action=ActAction.CLICK, x=1, y=1)
