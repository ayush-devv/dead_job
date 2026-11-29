---
description: Kill switch - stop every SnoozeHire module immediately
argument-hint: "[reason]"
allowed-tools: Bash(snoozehire policy kill:*)
---

Use the `conductor` skill. Run `snoozehire policy kill --reason "$ARGUMENTS"` right away,
without asking first (the kill switch must be one step). Confirm that every module is
stopped and that `snoozehire policy release` turns it off again.
