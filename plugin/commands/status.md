---
description: Show SnoozeHire's status - caps used today, pauses and the kill switch
allowed-tools: Bash(snoozehire policy status:*)
---

Use the `conductor` skill. Run `snoozehire policy status` and summarise it: what ran
today, caps left, any paused module and why, and whether the kill switch is on. If a
module is paused by a LinkedIn warning or a bounce spike, say so plainly and leave the
decision to resume to the user.
