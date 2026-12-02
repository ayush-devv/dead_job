"""Submission-endpoint interception on known ATS hosts (ADR-0005 decision 4, last bullet).

While the submit gate is closed, a request that looks like a known portal's final
application submission is aborted, so a control the gate did not recognise cannot
submit there. The patterns are deliberately narrow (blocking a step save would break
the flow); anything they miss is still caught by the BF2 backstop. They are best-effort
and are verified against real portals in spike S4 (live).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

__all__ = ["SUBMISSION_ENDPOINTS", "is_submission_request"]

SUBMISSION_ENDPOINTS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # Greenhouse hosted boards and the embed form.
        r"^https?://[^/]*greenhouse\.io/.*/applications?(?:[/?#]|$)",
        r"^https?://[^/]*greenhouse\.io/embed/job_app",
        # Lever's one-page form posts to /<company>/<posting>/apply.
        r"^https?://jobs\.(?:eu\.)?lever\.co/[^/]+/[^/]+/apply(?:[/?#]|$)",
        # Ashby's GraphQL submit mutation.
        r"^https?://[^/]*ashbyhq\.com/api/.*submit",
        # Workday candidate experience final submit.
        r"^https?://[^/]*myworkday(?:jobs|site)?\.com/wday/cxs/.*/(?:submit|submitApplication)",
        # LinkedIn Easy Apply submission.
        r"^https?://(?:www\.)?linkedin\.com/voyager/api/.*(?:jobApplications|easyApply).*submit",
        # Naukri: its Apply button posts the application at once; questions come after.
        r"^https?://(?:www\.)?naukri\.com(?::\d+)?/.*apply-workflow/v\d+/apply(?:[/?#]|$)",
    )
)
"""Known final-submission endpoints (POST/PUT only)."""

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})


def is_submission_request(method: str, url: str, extra: Iterable[re.Pattern[str]] = ()) -> bool:
    """True when ``method url`` looks like a final application submission."""
    if method.upper() not in _WRITE_METHODS:
        return False
    return any(p.search(url) for p in (*SUBMISSION_ENDPOINTS, *extra))
