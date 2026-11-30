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
   with `--ai` (a preview: nothing is stored yet). The script reads the resume, then the
   AI proposes what it missed; only facts copied from the resume's own lines are listed
   under `ai.accepted`, and `ai.rejected` gives the refused ones with the reason. If
   `ai.note` says the AI could not read it (no Claude token yet), carry on with the
   script's facts: the console's resume step can let the AI read it later. Summarise the
   facts it found, the AI's ones included. Ask the user to confirm or correct them;
   never add a fact they did not confirm. Only after they confirm, run
   `snoozehire profile import "$ARGUMENTS" --ai --save` to store the fact bank exactly as
   shown, adding `--drop ID` for each AI fact the user did not confirm.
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
5. Run `snoozehire console open`. If it says the console is not running, tell the user
   to start it in a separate terminal window and leave that window open, because it
   also runs the engine: `snoozehire console serve` (test sites only) or
   `snoozehire console serve --live` (real sites). Then run `snoozehire console open`
   again. Tell the user to finish there: roles, cities and salary in the setup wizard,
   a review of "Profile and standing answers" (EEO answers default to "prefer not to
   say"), then the Claude token, Gmail app password and the LinkedIn sign-in (they type
   passwords themselves, never in chat).
6. Recommend `dry_run: true` in the config for the first runs (everything except submit
   and send), then one real application with `caps.applications_per_day: 1` before
   raising the caps.
