"""``snoozehire doctor``: one health check of everything SnoozeHire needs (ON7, H8, TM3).

* :mod:`.checks`: the checks (config, store and schema, mail, Claude token, caps, the
  member's browser over CDP or the local Chromium and profile, the PDF and LaTeX
  toolchains, the adapters and the engine tools).
* :mod:`.cli`: the top-level ``snoozehire doctor`` command.

Importing this package is cheap and has no side effects; the engine is only imported and
built when the command runs.
"""
