---
description: Review jobs SnoozeHire parked for you, and why
allowed-tools: Bash(snoozehire console open:*)
---

Use the `conductor` skill. Run `snoozehire console open` and point the user to "Needs
attention". Explain the common reasons: a sign-in or CAPTCHA, a screening question with
no saved answer (answer it once and it is saved), a sensitive field, an unknown location,
or an unconfirmed submit (`unknown`, which is never retried blindly). Never resolve a
parked job yourself.
