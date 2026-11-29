---
description: Resume a paused SnoozeHire module (or all)
argument-hint: "[apply|discovery|collector|outreach|monitor|inbox|all]"
allowed-tools: Bash(snoozehire policy status:*), Bash(snoozehire policy resume:*)
---

Use the `conductor` skill. First run `snoozehire policy status`. If a module was paused
automatically (LinkedIn warning, bounce threshold, budget stop, adapter failures), explain
why and ask the user to confirm before resuming. The module is required: use the one the
user named (`$ARGUMENTS`), or `all` when they named none (`all` also lifts automatic
pauses). Then run `snoozehire policy resume <module>`.
