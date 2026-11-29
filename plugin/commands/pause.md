---
description: Pause SnoozeHire (one module, or all of them)
argument-hint: "[apply|discovery|collector|outreach|monitor|inbox]"
allowed-tools: Bash(snoozehire policy pause:*)
---

Use the `conductor` skill. Run
`snoozehire policy pause $ARGUMENTS --reason "paused from Claude Code"` (no argument
pauses every module) and confirm what is paused.
