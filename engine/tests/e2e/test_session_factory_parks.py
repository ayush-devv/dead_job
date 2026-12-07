"""The park for an apply link that redirects off the job's pinned hosts (ADR-0005)."""

from __future__ import annotations

import pytest

from snoozehire.app.sessions import off_pin_park
from snoozehire.contracts.errors import Blocked
from snoozehire.contracts.jobs import ParkReason


def test_a_redirect_to_an_allowable_host_offers_approve_once() -> None:
    """Seen live: an apply link to the employer's Workday tenant parked as "other" with
    only "apply by hand"; it now names the host so the member (or the opt-in) can allow
    it and continue."""
    park = off_pin_park("acme.wd5.myworkdayjobs.com").info
    assert park.reason is ParkReason.SITE_NOT_ALLOWED
    assert park.host == "acme.wd5.myworkdayjobs.com"
    assert park.action is not None
    assert "allow" in park.action


@pytest.mark.parametrize("host", ["www.linkedin.com", "127.0.0.1"])
def test_a_redirect_to_a_host_that_may_never_be_allowed_keeps_the_old_park(host: str) -> None:
    park = off_pin_park(host).info
    assert park.reason is ParkReason.OTHER
    assert park.host is None


def test_a_redirect_to_a_bot_check_is_a_bot_wall() -> None:
    """Seen live: Radware's validate.perfdrive.com parked as a site to allow."""
    error = off_pin_park("validate.perfdrive.com")
    assert isinstance(error, Blocked)
    assert error.info.reason is ParkReason.BOT_WALL
    assert error.info.host is None
