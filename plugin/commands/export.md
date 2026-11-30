---
description: Export all of your SnoozeHire data as one zip file
argument-hint: "<output .zip file>"
allowed-tools: Bash(snoozehire store export:*)
---

Use the `conductor` skill. Run `snoozehire store export "$ARGUMENTS"` and tell the user
where the zip file is (the command prints it; `.zip` is added when missing). It holds
every database row as `database.json` and their files: profile, fact bank, Q&A bank,
resumes, job-description snapshots, evidence screenshots and settings. Passwords and
tokens are listed by name only, never their values. It contains personal data (theirs
and recruiters'): remind them to keep it private.
