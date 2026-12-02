# Writing an adapter or a playbook

SnoozeHire grows by contribution (PR-5): a new portal, job source or playbook is a
self-contained change with offline tests, and no core change is needed. Read
`CONTRIBUTING.md` first (personal device, DCO sign-off, no personal data).

## Pick the right kind of contribution

| You want to... | Contribute | Lives in |
|---|---|---|
| Teach runs how a portal behaves | A **playbook** skill | `skills/playbook-<portal>/SKILL.md` |
| Apply on a portal deterministically (fast, cheap, testable) | A **tier-1 apply adapter** | `engine/src/snoozehire/adapters/` |
| Find jobs from a new place | A **source adapter** | `engine/src/snoozehire/discovery/` |
| Send alerts somewhere new | A **notifier** | `engine/src/snoozehire/notify/` |

All of them implement contracts in `engine/src/snoozehire/contracts/` and declare the
contract version they support (`CONTRACT_VERSION`, X5).

## Apply adapters (X2, ADR-0005)

An apply adapter implements `ApplyAdapter`:

```python
class MyPortalAdapter:
    name = "myportal"
    portal = PortalKind.UNKNOWN  # or a new PortalKind value
    contract_version = CONTRACT_VERSION

    def detect(self, url: str, html: str | None = None) -> float: ...
    async def fill(self, ctx: ApplyContext) -> FillReport: ...
    async def submit(self, ctx: ApplyContext) -> ApplyOutcome: ...
    async def verify(self, ctx: ApplyContext) -> ApplyOutcome: ...
```

Rules the engine enforces (your adapter can't get around them):

- You get a gated `ApplySession`, never the raw browser. Navigation and typing are pinned
  to the job's hosts; `act` refuses submit-like controls and Enter in text fields.
- **Only `ctx.session.submit_application(...)` submits**, after the idempotency key,
  caps, kill switch, ATS-loop outcome and pre-submit evidence are checked.
- After every `act` the confirmation backstop runs: if a "Next" actually submitted, the
  job is recorded as `submitted (unplanned)` and can never be submitted again.
- `submitted` needs a detected confirmation URL or text (BF2). Otherwise return
  `unknown`.
- Answers come from `ctx.answers` only. A question without a saved answer, or a sensitive
  field, returns a `FillReport` with `park` set (BF7, BF11). Never guess.
- Secrets: `fill_credential` and `fill_otp` type them; you never see them.
- CAPTCHA, bot wall, 2FA: park (`Blocked`), never retry around it (BF5).
- Adapters can't read secrets beyond what their contract grants (SEC3): there is no
  vault access in `ApplyContext`.

### Questions after the Submit (the Naukri adapter)

Some sites ask their questions only after the click that sends the application. On
Naukri the Apply click sends it, then a chat drawer asks the recruiter's questions one
at a time; closing the drawer does not take the application back. `adapters/naukri.py`
is the example to copy for such a site:

- `ctx.session.begin_submit(...)` presses Submit with every check of
  `submit_application` but holds the outcome open (`is_held(output)`); nothing is
  recorded yet. Then answer the site's questions with ordinary `act` calls (they are not
  Submits: the application already went out).
- `ctx.session.settle_submit()` records the outcome exactly once: `submitted` on the
  site's confirmation, else `unknown`. A confirmation an answer's Save brings up is the
  held press's outcome, never a second, unplanned submit. If the run dies before
  settling, closing the session records `unknown`.
- Everything after `begin_submit` must end in `settle_submit`: catch errors in the
  question loop, settle, and return the settled outcome. Never park after the press: the
  job could then be tried again although it was sent.
- A question with no saved answer is skipped with the site's own "skip" control, never
  guessed, and kept for the member with `ctx.answers.note_waiting(...)` when the answer
  provider supports it (`NotesWaiting`).
- A site whose Submit has no submit-like name and sits outside any form gets a gate rule
  keyed to its element id on its host (`SITE_SUBMIT_IDS` in `browser/classify.py`), and
  its apply request goes in `SUBMISSION_ENDPOINTS` so nothing else can send it.

If the portal's resume upload takes only some formats, say so with a `resume_formats`
property, most preferred first (with `BaseFormAdapter`, set the class attribute
`accepted_resume_formats`). A portal that rejects PDF declares `(OutputFormat.DOCX,)`, and
the engine renders that job's resume as DOCX before the adapter runs (C11).

## Source adapters (X1)

A source adapter implements `SourceAdapter.discover(query, ctx) -> DiscoveryResult`:
normalised `JobPosting` records with source IDs. Report `blocked` separately from
`zero_results` (BF16). LinkedIn sources charge every page action through `ctx.policy`
(S1). No proxies, no evasion.

## Offline fixtures and tests (X4)

Every adapter ships fixtures and tests that run without network or accounts:

- Save pages under `engine/tests/fixtures/<module>/<portal>/` and **scrub them**: no real
  names, emails, phone numbers, job IDs, company tenants or tokens. Use the synthetic
  persona Asha Test (`asha.test@example.com`) and fictional companies.
- Tests use the local testbed portal and fake mail servers, never real sites. Live tests
  are marked `@pytest.mark.live` and skipped by default.
- `uv run pyright` (strict) and `uv run pytest` must pass on macOS, Windows and Linux.

## Playbooks (skills)

A playbook is Markdown for model runs on a portal (see `skills/README.md`):

```markdown
---
name: playbook-myportal
description: Apply on MyPortal (jobs.myportal.example) with the engine's gated browser tools.
---
# MyPortal
URL shape, account rules, step order, widgets and quirks, success signal.
```

Describe steps with the engine tools only (`observe`, `act`, `extract`,
`lookup_answer`, `fill_credential`, `fill_otp`, `submit_application`, `park_job`). Never
describe page-script tricks, and never include anyone's personal data.

## The learning loop (X6)

When a tier-2 run succeeds on an unknown portal, SnoozeHire saves a masked action trace
and **proposes** a tier-1 adapter or playbook as a reviewable diff. Nothing is applied
automatically: a person reviews it and opens a pull request.

## Portal status (X7)

`docs/user/portal-status.md` is generated by `snoozehire server status-matrix` from
adapter health. When you verify an adapter on a real portal, say so in your pull request;
when one breaks, use the "portal broke" issue template.
