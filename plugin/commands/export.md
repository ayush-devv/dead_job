---
description: Export all of your SnoozeHire data as JSON
argument-hint: "<output file>"
allowed-tools: Bash(snoozehire store export:*)
---

Use the `conductor` skill. Run `snoozehire store export "$ARGUMENTS"` and tell the user
where the file is. It contains personal data (theirs and recruiters'): remind them to keep
it private.
