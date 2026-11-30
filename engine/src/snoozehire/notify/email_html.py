"""HTML versions of the member's alert and digest emails (E6, ADR-0008).

Sent as the ``text/html`` alternative of the plain-text body, which stays the source of
truth (screen readers, WhatsApp and plain-text mail clients read that). Layout is
table-based with inline styles, the subset every mail client renders. Every value is
untrusted (a recruiter's subject, a sender name): all of it is HTML-escaped, and only
``http``/``https`` links become anchors.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from datetime import date
from urllib.parse import urlsplit

from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.connectors import Notification, NotificationKind

__all__ = ["alert_html", "console_url", "digest_html"]

_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_INK = "#1f2328"
_MUTED = "#57606a"
_RULE = "#e3e5e8"
_BADGES: dict[NotificationKind, tuple[str, str]] = {
    NotificationKind.OFFER: ("#dafbe1", "#116329"),
    NotificationKind.INTERVIEW: ("#ddf4ff", "#0550ae"),
    NotificationKind.ASSESSMENT: ("#fbefff", "#6639ba"),
    NotificationKind.ACTION_NEEDED: ("#fff8c5", "#7d4e00"),
    NotificationKind.KILL_SWITCH: ("#ffebe9", "#a40e26"),
    NotificationKind.PAUSED: ("#ffebe9", "#a40e26"),
    NotificationKind.TOKEN_INVALID: ("#ffebe9", "#a40e26"),
}
_FACT = re.compile(r"^(From|Received|Due|Company|Role|Job): (.+)$")
"""Leading ``Label: value`` lines of an alert body, shown as a small table."""


def console_url(config: SnoozeHireConfig) -> str | None:
    """The console's "Needs attention" page on a laptop; None on a server, whose
    address the engine does not know."""
    if config.console.mode is not RunMode.LAPTOP:
        return None
    host = config.console.host
    host = f"[{host}]" if ":" in host else host
    return f"http://{host}:{config.console.port}/attention"


def _e(text: str) -> str:
    return html.escape(text, quote=True)


def _label(kind: NotificationKind) -> str:
    return kind.value.replace("_", " ").capitalize()


def _badge(kind: NotificationKind) -> str:
    bg, fg = _BADGES.get(kind, ("#eaeef2", _MUTED))
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        f'background:{bg};color:{fg};font-weight:600;font-size:12px;">{_e(_label(kind))}</span>'
    )


def _safe_link(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    return url.strip() if parts.scheme in {"http", "https"} and parts.netloc else None


def _paragraphs(text: str) -> str:
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    return "".join(
        f'<p style="margin:0 0 12px;">{"<br>".join(_e(line) for line in b.splitlines())}</p>'
        for b in blocks
    )


def _split_facts(body: str) -> tuple[list[tuple[str, str]], str]:
    """Leading ``Label: value`` lines, then the rest of the body."""
    facts: list[tuple[str, str]] = []
    lines = body.strip().splitlines()
    index = 0
    while index < len(lines) and (match := _FACT.match(lines[index].strip())):
        facts.append((match.group(1), match.group(2)))
        index += 1
    return facts, "\n".join(lines[index:])


def _facts_table(facts: Sequence[tuple[str, str]]) -> str:
    if not facts:
        return ""
    rows = "".join(
        f'<tr><td style="padding:3px 12px 3px 0;color:{_MUTED};white-space:nowrap;'
        f'vertical-align:top;">{_e(label)}</td>'
        f'<td style="padding:3px 0;color:{_INK};">{_e(value)}</td></tr>'
        for label, value in facts
    )
    return (
        f'<tr><td style="padding:4px 24px 8px;"><table role="presentation" cellpadding="0" '
        f'cellspacing="0" style="font-size:14px;">{rows}</table></td></tr>'
    )


def _button(url: str, text: str) -> str:
    return (
        f'<tr><td style="padding:4px 24px 20px;"><a href="{_e(url)}" '
        f'style="display:inline-block;padding:8px 16px;border-radius:6px;background:#1f6feb;'
        f'color:#ffffff;text-decoration:none;font-weight:600;font-size:14px;">{_e(text)}</a>'
        f"</td></tr>"
    )


def _page(header: str, rows: str, console: str | None) -> str:
    footer = "Open the SnoozeHire console for details."
    if console:
        footer = (
            f'Open the <a href="{_e(console)}" style="color:#0969da;">SnoozeHire console</a> '
            f"for details (on the computer that runs it)."
        )
    return (
        "<!doctype html>"
        '<html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:0;background:#f4f5f7;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:#f4f5f7;padding:24px 12px;"><tr><td align="center">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="max-width:560px;background:#ffffff;border:1px solid {_RULE};border-radius:8px;'
        f'font-family:{_FONT};color:{_INK};text-align:left;">'
        f'<tr><td style="padding:14px 24px;border-bottom:1px solid {_RULE};font-size:13px;'
        f'color:{_MUTED};">{header}</td></tr>'
        f"{rows}"
        f'<tr><td style="padding:14px 24px;border-top:1px solid {_RULE};font-size:12px;'
        f'color:{_MUTED};">{footer}</td></tr>'
        "</table></td></tr></table></body></html>"
    )


def alert_html(notification: Notification, *, console: str | None = None) -> str:
    """One alert: a kind badge, the mail's subject, who sent it and when, its start."""
    prefix = f"{_label(notification.kind)}: "
    title = notification.title.removeprefix(prefix)
    facts, rest = _split_facts(notification.body)
    rows = (
        f'<tr><td style="padding:18px 24px 6px;font-size:18px;font-weight:600;'
        f'line-height:1.35;">{_e(title)}</td></tr>'
        f"{_facts_table(facts)}"
    )
    if rest.strip():
        rows += (
            f'<tr><td style="padding:8px 24px 8px;font-size:14px;line-height:1.5;">'
            f'<div style="border-left:3px solid {_RULE};padding-left:12px;color:{_INK};">'
            f"{_paragraphs(rest)}</div></td></tr>"
        )
    link = _safe_link(notification.link)
    if link:
        rows += _button(link, "Open")
    header = f"SnoozeHire &middot; {_badge(notification.kind)}"
    return _page(header, rows, console)


def digest_html(
    items: Sequence[Notification],
    *,
    day: date,
    extra_lines: Sequence[str] = (),
    console: str | None = None,
) -> str:
    """The daily digest: the run summary lines, then one entry per update."""
    rows = (
        f'<tr><td style="padding:18px 24px 6px;font-size:18px;font-weight:600;">'
        f"Daily summary for {_e(day.isoformat())}</td></tr>"
    )
    if extra_lines:
        rows += (
            f'<tr><td style="padding:4px 24px 8px;font-size:14px;line-height:1.5;">'
            f"{'<br>'.join(_e(line) for line in extra_lines)}</td></tr>"
        )
    if not items:
        rows += (
            f'<tr><td style="padding:4px 24px 16px;font-size:14px;color:{_MUTED};">'
            "No new updates.</td></tr>"
        )
    for item in items:
        link = _safe_link(item.link)
        title = _e(item.title.removeprefix(f"{_label(item.kind)}: "))
        if link:
            title = f'<a href="{_e(link)}" style="color:#0969da;">{title}</a>'
        lines = [line.strip() for line in item.body[:300].splitlines() if line.strip()]
        body = (
            f'<div style="color:{_MUTED};margin-top:4px;">'
            f"{'<br>'.join(_e(line) for line in lines)}</div>"
            if lines
            else ""
        )
        rows += (
            f'<tr><td style="padding:10px 24px;border-top:1px solid {_RULE};font-size:14px;'
            f'line-height:1.45;">{_badge(item.kind)} {title}{body}</td></tr>'
        )
    return _page("SnoozeHire", rows, console)
