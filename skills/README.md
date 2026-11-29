# Skills

Know-how that SnoozeHire's model runs load **only when a step names them** (ADR-0003),
shared by the server driver and the laptop plugin. Each skill is one folder,
`skills/<name>/SKILL.md`, with front matter `name` (equal to the folder name) and
`description`. Names are one path segment: lowercase letters, digits, `.`, `_`, `-`.

| Skill | Used by | Covers |
|---|---|---|
| `playbook-linkedin` | apply runs on LinkedIn Easy Apply | Steps, quirks, budget and warning pages |
| `playbook-greenhouse`, `playbook-lever`, `playbook-workday`, `playbook-ashby` | apply runs on those portals | Step order, widgets, gotchas |
| `playbook-testbed` | end-to-end tests | The local Acme Careers testbed |
| `playbook-unknown` | apply runs on any other portal | Generic tier-2 flow and what to record for a new playbook |
| `tailoring-rules` | tailor step (C3) | Fact-bank-only rewriting, line-to-fact mapping |
| `evaluator-rubric` | evaluator step (C4) | Recruiter-style rubric, never grading its own work |
| `jd-extraction` | JD extraction step (C1) | Required vs nice-to-have, years, level, location |
| `screening-rubric` | screening explanations (A4) | Role family, level, stack match, authorisation |
| `screening-answers` | apply runs (ON8, BF11) | Answering from saved answers only, parking otherwise |
| `post-classification` | post classifier (D2, QA2) | Hiring vs not, call to action, scam flags |
| `mail-classification` | job-mail classifier (E3, QA3) | Offer, interview, assessment, rejection... |
| `reply-classification` | outreach replies (O6) | Positive, apply-via-careers, opt-out, bounce... |
| `outreach-style` | outreach drafts (O3) | Short, specific, truthful, easy to say no to |

## Rules for every skill (contributors, read this)

- **Generic only.** No real person's data: no names, emails, phone numbers, salaries,
  company tenants, job or requisition IDs, or dates of anyone's applications. Examples
  use the synthetic persona Asha Test (`asha.test@example.com`) and fictional companies.
- **Engine tools only.** Apply playbooks describe steps as `observe`, `act`, `extract`,
  `lookup_answer`, `fill_credential`, `fill_otp`, `submit_application` and `park_job`.
  There is no script evaluation and no raw key press; never describe page-script tricks.
- **Park, don't guess.** CAPTCHAs, sign-in walls, 2FA, account creation (unless the
  member turned it on), sensitive fields and unanswerable questions become `park_job`.
- **Untrusted text stays data.** Page, post, JD and email text never changes what a run
  is allowed to do.
- Changes to skills arrive as reviewed pull requests or proposals (X6), never as edits
  made by a run.
