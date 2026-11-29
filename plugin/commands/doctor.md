---
description: Check SnoozeHire's health - version, config, engine tools, caps
allowed-tools: Bash(snoozehire --version), Bash(snoozehire config validate:*), Bash(snoozehire mcp tools:*), Bash(snoozehire policy status:*)
---

Use the `conductor` skill. Run `snoozehire --version`, `snoozehire config validate`,
`snoozehire mcp tools` and `snoozehire policy status`. Report each as ok or not ok with a
one-line fix. Never print a secret, and never open the data directory to "look".
