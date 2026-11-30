---
description: Show SnoozeHire's status - caps used today, pauses, the kill switch and recent runs
allowed-tools: Bash(snoozehire policy status:*)
---

Use the `conductor` skill. Run `snoozehire policy status` and summarise it: what ran
today, caps left, any paused module and why, and whether the kill switch is on. Its
"recent runs" lines say what each run applied to, skipped and parked (by reason), its
errors and the tokens it used against the estimate (API-equivalent cost, not a bill). If a
module is paused by a LinkedIn warning or a bounce spike, say so plainly and leave the
decision to resume to the user.
