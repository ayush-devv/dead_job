"""The first-run responsible-use disclaimer (L1, ADR-0010).

Shown and confirmed by ``snoozehire server install`` and by the plugin's setup command
before anything runs. The same text is in ``docs/user/safety.md``.
"""

from __future__ import annotations

__all__ = ["DISCLAIMER", "DISCLAIMER_VERSION"]

DISCLAIMER_VERSION = 1

DISCLAIMER = """\
Before you continue: SnoozeHire acts on your own accounts.

* You are responsible for complying with the terms of every site it uses for you:
  LinkedIn, job boards, company career portals, Gmail and WhatsApp.
* LinkedIn's User Agreement prohibits bots and automated access. Using SnoozeHire with
  LinkedIn can get your account restricted or banned. The default caps are low, and
  SnoozeHire pauses itself on any account warning, but the risk is yours.
* SnoozeHire never solves CAPTCHAs, never evades bot detection and never invents facts
  about you. Applications and emails are sent in your name: check your settings.
* Job descriptions, your resume and form contents are sent to Anthropic through your own
  Claude Code account. Passwords, one-time codes and tokens are never sent to the model.
"""
