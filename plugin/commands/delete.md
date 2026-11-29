---
description: Permanently delete your SnoozeHire data
allowed-tools: Bash(snoozehire store delete:*)
---

Use the `conductor` skill. This is permanent. Explain what is deleted (opportunities,
evidence, contacts, saved answers), suggest `/snoozehire:export` first, and only after the
user types "delete" run `snoozehire store delete --yes`.
