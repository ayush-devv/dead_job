---
description: Set up SnoozeHire - responsible-use notice, config, resume import, then the console for accounts
argument-hint: "[path to your resume]"
allowed-tools: Bash(snoozehire config init:*), Bash(snoozehire config validate:*), Bash(snoozehire profile import:*), Bash(snoozehire profile edit:*), Bash(snoozehire profile show:*), Bash(snoozehire console open:*)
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
   Store the profile answers the user gave, exactly as given, with one
   `snoozehire profile edit` command: `--name` and `--email` if there is no profile yet,
   `--work-auth CC=STATUS` once per country (STATUS: `citizen`, `authorized`,
   `authorized_needs_sponsorship`, `needs_sponsorship` or `not_authorized`),
   `--notice-days N`, `--expected-pay "AMOUNT CURRENCY year"` and `--relocate` or
   `--no-relocate`. Leave out anything they did not answer; never guess. Jobs in a
   country without a work-authorisation answer are skipped. Run `snoozehire profile show`
   and read the result back for the user to confirm.
5. Run `snoozehire console open` and tell the user to finish there: roles, cities and
   salary in the setup wizard, a review of "Profile and standing answers" (EEO answers
   default to "prefer not to say"), then the Claude token, Gmail app password and the
   LinkedIn sign-in (they type passwords themselves, never in chat).
