---
description: Pause SnoozeHire (one module, or all of them)
argument-hint: "[apply|discovery|collector|outreach|monitor|inbox|all]"
allowed-tools: Bash(snoozehire policy pause:*)
---

Use the `conductor` skill. The module is required: use the one the user named
(`$ARGUMENTS`), or `all` when they named none. Run
`snoozehire policy pause <module> --reason "paused from Claude Code"` and confirm what is
paused.
