---
description: Check SnoozeHire's health - config, database, mail, Claude token, caps, browser, PDF toolchain, adapters
allowed-tools: Bash(snoozehire --version), Bash(snoozehire doctor:*)
---

Use the `conductor` skill. Run `snoozehire doctor` (it checks the config, the database
and its schema, the Gmail connection, the Claude token, the kill switch, pauses and caps,
the browser session and profile, the PDF and LaTeX toolchains, each adapter's contract
version and health, and the engine tools). Report each `FAIL` and `WARN` line with its
`fix:` line, then the totals. If Chromium is missing, offer
`snoozehire doctor --install-browsers` and run it only after the user says yes. Never
print a secret, and never open the data directory to "look".
