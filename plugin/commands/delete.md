---
description: Permanently delete your SnoozeHire data
allowed-tools: Bash(snoozehire store delete:*)
---

Use the `conductor` skill. This is permanent. Explain what is deleted: every
opportunity and its history, contacts and outreach, saved answers (the Q&A bank), the
profile and fact bank, imported and tailored resumes, evidence screenshots, the browser
profile (so LinkedIn and portal sign-ins are gone), the settings file, the engine's run
history, and every stored password and token, in the OS keychain too. Suggest
`/snoozehire:export` first and `/snoozehire:stop` so nothing is running, and only after
the user types "delete" run `snoozehire store delete --yes`. Afterwards setup
starts fresh with `/snoozehire:setup`.
