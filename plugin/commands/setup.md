---
description: Set up SnoozeHire - responsible-use notice, config, resume import, then the console for accounts
argument-hint: "[path to your resume]"
allowed-tools: Bash(snoozehire config init:*), Bash(snoozehire config validate:*), Bash(snoozehire profile import:*), Bash(snoozehire console open:*)
---

Use the `conductor` skill.

1. Show the first-run notice from the conductor skill and wait for an explicit "yes".
   Stop if the user does not agree.
2. Run `snoozehire config init` (it never overwrites an existing config), then
   `snoozehire config validate`. Explain any error in plain words.
3. If the user gave a resume path ($ARGUMENTS), run `snoozehire profile import "$ARGUMENTS"`
   (a preview: nothing is stored yet) and summarise the facts it found. Ask the user to
   confirm or correct them; never add a fact they did not confirm. Only after they
   confirm, run `snoozehire profile import "$ARGUMENTS" --save` to store the fact bank.
4. Ask only what can't be inferred: target roles, cities (or "anywhere"), remote
   preference, expected salary, notice period and work authorisation per country.
5. Run `snoozehire console open` and tell the user to finish there: Claude token, Gmail
   app password and the LinkedIn sign-in (they type passwords themselves, never in chat).
