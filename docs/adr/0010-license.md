# ADR-0010: License

- **Status:** Accepted (29 November 2026; delegated by the owner)

## Context
The repo is already public, and with no license all rights are reserved, so nobody can legally reuse it or contribute. We plan to reuse **Resume-Matcher (Apache-2.0)**, **JobSpy (MIT)** and **Reacher (MIT per its LICENSE file, as read 28 November 2026; re-check before bundling)**. We only take ideas from AGPL, CC BY-NC-SA and Commons Clause projects (L3).

## Options
| Option | For | Against |
|---|---|---|
| **Apache-2.0** | Permissive, with a patent grant. Compatible with MIT and Apache dependencies. Easy for contributors and companies | Allows closed forks |
| MIT | Simplest | No patent grant |
| AGPL-3.0 | Forces hosted forks to publish their changes | Puts off contributors and adopters. Not needed, because the project hosts nothing |

## Decision
**Apache-2.0.** Contributions use **DCO sign-off** (`git commit -s`), not a CLA. A **responsible-use statement** in the README covers site terms, caps and the non-goals. It's guidance, not a license restriction, so the license stays OSI-approved.

## Consequences
- **Good:** dependencies can be reused cleanly, and contribution is easy.
- **Bad:** someone could build a closed fork, which we accept.
- **Follow-up:** `LICENSE` added to the repo, with a NOTICE file when Apache-licensed code is bundled.
