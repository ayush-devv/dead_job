# SnoozeHire Architecture

_Last updated: 2026-11-30 · **Status: Final v1.0, built and tested offline** (multi-agent build, 30 November 2026; see the [build report](build/BUILD_REPORT.md)). Not yet verified live: spikes S2, S3, S5 and S6, S4 on real portals, and the team pilot are open (§8, §10) · Code: [github.com/ayush-devv/dead_job](https://github.com/ayush-devv/dead_job) · License: Apache-2.0_

## 1. Goals and scope

SnoozeHire is an open-source job-search agent for software engineers. It:
- finds jobs;
- tailors a truthful resume per job (max 3 ATS rounds, 90% target);
- applies on LinkedIn Easy Apply and company portals, including email OTPs;
- emails hiring-post authors who ask for it;
- tracks every opportunity across Gmail and the LinkedIn inbox.

It runs **for a small team on a self-hosted home or office server**, where each member applies for themselves with their **own Claude Code token**. It also runs **on a laptop** as a Claude Code plugin.

Full requirements: [`requirements.md`](requirements.md) (locked v1.0 + change log). Sizing: [`sizing.md`](sizing.md).

Key numbers:

| Area | Numbers |
|---|---|
| Per member | ≤25 applications/day, ≤25 cold emails/day, ≈200–220 LinkedIn page actions/day |
| Per application | ≤15 LLM turns on known portals, ≤3M input tokens, baseline context ≤40k |
| Team server (5 members) | 3 overlapping jobs, ~7 h overnight window, 4 cores / 8 GB / 50 GB |

**In one sentence:** code enforces the rules, Claude does the judgment, each job gets a fresh context, and every side effect goes through the engine.

## 2. System context (C4 L1)

```mermaid
flowchart LR
  member(["Team member"]) --> sh["SnoozeHire: home team server or laptop"]
  admin(["Team admin"]) --> sh
  sh --> claude["Claude Code, member's own token"]
  sh --> li["LinkedIn"]
  sh --> ats["Company career portals: Workday, Greenhouse, Lever and more"]
  sh --> boards["Job boards and public ATS job APIs, including Naukri"]
  sh --> gmail["Member's Gmail via app password"]
  sh --> posters(["Recruiters and hiring-post authors"])
  sh --> wa["WhatsApp Business Cloud API"]
  sh --> gs["Google Sheets, optional one-way sync"]
```

## 3. Containers (C4 L2): team server

```mermaid
flowchart TB
  subgraph host["Home or office Linux server, Docker Compose"]
    subgraph eng["Engine container, trusted"]
      console["Web console: FastAPI and HTMX"]
      hook["WhatsApp webhook app, own port 8767"]
      spine["Spine: DBOS workflows, queues, schedules"]
      tools["MCP tool server, one token per job"]
      gate["Policy and submit gate"]
      adapters["Adapters: tier 1 scripts, tier 2 observe act extract"]
      store[("SQLite: state, budgets, idempotency keys")]
      vault[("Encrypted secrets")]
    end
    subgraph wk["Worker container, one per member"]
      chrome["Headed Chromium, persistent profile, Xvfb"]
      vnc["noVNC sign-in view"]
      runs["Claude Code headless runs, clean config, engine tools only"]
      sup["Run supervisor"]
    end
  end
  ts["Tailscale serve and funnel"] --> console
  ts -->|"funnel, public: WhatsApp webhook only"| hook
  spine --> sup
  sup --> runs
  runs -->|"scoped engine tools"| tools
  tools --> gate
  gate --> adapters
  adapters -->|"CDP, internal network"| chrome
  console --> vnc
  gate --> store
  gate --> vault
  spine --> store
```

**Laptop mode:** the same engine package runs locally (`uv tool install snoozehire`) with SQLite in the user data directory, OS-keychain secrets and local Playwright Chromium. `snoozehire console serve` hosts the engine runtime (tool server, DBOS spine, schedules, maintenance). Job runs call `claude -p` locally with the token from `claude setup-token`, stored in the keychain at setup, exactly as on the server. The Claude Code plugin is a thin conductor that runs with the user's own `/login`. Its commands call the `snoozehire` CLI or open the console. Its `.mcp.json` runs `snoozehire mcp serve`, a **read-only** stdio server (status, parked jobs) that exposes no job tools (build note, §10).

## 4. Engine components (C4 L3)

| Component | Responsibility | Requirements | ADR |
|---|---|---|---|
| Spine (DBOS) | Job workflow per opportunity, the ATS loop (tailor → code score → separate evaluator, max 3), schedules and run windows, per-member queues (1 LinkedIn job) and a server-wide limit (3), crash recovery | C5–C7, H1, H3, H10, TM7 | 0003, 0009 |
| Policy | Caps, the LinkedIn action budget, T7 budgets, kill switch and auto-pause, idempotency keys, autonomy switches | S1, S6, S7, T7, H6, H7, R1 | 0001, 0003 |
| MCP tool server | Engine tools for job runs, scoped per job token; schema-validated inputs | S3, TM9 | 0003, 0007 |
| Browser control | Tier-1 adapters, tier-2 `observe / act / extract`, **submit gate**, domain pinning, BF2 confirmation backstop, learning loop | R1, B1–B6, X6 | 0005 |
| Mail connector | IMAP/SMTP: scoped OTP fetch, job-mail monitor, allowlisted idempotent sending | B4, E3, O4, S6 | 0006 |
| Vault | Envelope encryption of member secrets; `fill_credential` without exposing secrets to the model | SEC1, TM3 | 0007 |
| Store | SQLAlchemy + Alembic; every query scoped by member; unique constraints for exactly-once | E1, X8, C10, IN4 | 0009 |
| Console and notifiers | Setup wizard, monitoring sheet, Needs attention, sign-in view, admin; WhatsApp (official) + email digest; one-way Google Sheets sync | TM5, E6, E7, H8 | 0008 |
| Source adapters | LinkedIn search and posts, JobSpy boards incl. Naukri, job-alert emails, public ATS APIs | A1, D1, BF16, BF21, BF22 | 0003 |

Skills (shared by both drivers) hold the playbooks, tailoring rules, rubrics and outreach style. Each run loads only what it needs.

## 5. Key flow: one application on the team server

```mermaid
sequenceDiagram
  participant S as Spine
  participant E as Engine policy and tools
  participant R as Claude Code run
  participant B as Member browser
  participant G as Gmail
  S->>E: next job for member M, check caps, budget and kill switch
  S->>S: BF1 plain HTTP check that the posting is still open
  S->>R: tailor run, fresh context, fact bank only, best resume track
  R-->>S: tailored resume
  S->>S: code ATS score, then a separate evaluator run, retry at most 3 rounds
  S->>R: apply run with J-scoped engine tools
  R->>E: observe and act on the form
  E->>B: fill fields through adapter, domain pinned
  B-->>E: portal asks for an email code
  E->>G: fetch OTP, expected sender, short window, at most 2 reads
  E->>B: type code, never shown to the model
  R->>E: submit_application with idempotency key
  E->>E: refuse if key used, cap hit or kill switch on
  E->>B: click submit
  B-->>E: confirmation page detected, evidence saved
  E-->>S: submitted, usage recorded
```

## 6. Decision index

| ADR | Title | Status |
|---|---|---|
| [0001](adr/0001-orchestration-model.md) | Orchestration: a code engine with a server driver (headless `claude -p` per job, the member's own token) and a laptop plugin driver | Accepted (pilot gates open) |
| [0002](adr/0002-build-and-run-location.md) | Personal dev setup; home or office team server over Tailscale; repo `ayush-devv/dead_job` | Accepted |
| [0003](adr/0003-agent-architecture-layers.md) | No third-party agent framework: DBOS spine + Claude Code brain + Skills + tiered browser + spine-run evaluator loop | Accepted (DBOS spike) |
| [0004](adr/0004-engine-language-runtime.md) | Python 3.12+ with `uv` | Accepted |
| [0005](adr/0005-browser-and-submit-gating.md) | A headed Chromium per member over CDP; noVNC sign-in; three tiers; the submit gate + BF2 backstop; domain pinning | Accepted |
| [0006](adr/0006-gmail-access-and-otp.md) | Gmail app password (IMAP/SMTP); engine-scoped OTP, monitor and send; no OAuth for now | Accepted |
| [0007](adr/0007-security-model.md) | Trust zones, tool-less runs, envelope encryption, per-member workers, Tailscale identity, one verified public webhook | Accepted |
| [0008](adr/0008-console-and-notifications.md) | FastAPI + HTMX console; one-way Sheets sync via a service account; WhatsApp Cloud API + email digest | Accepted |
| [0009](adr/0009-data-model-and-storage.md) | SQLite by default (Postgres optional); SQLAlchemy + Alembic; core entities | Accepted |
| [0010](adr/0010-license.md) | Apache-2.0, DCO sign-off, a responsible-use statement | Accepted |
| [0011](adr/0011-packaging-and-deployment.md) | Monorepo; `uvx snoozehire server install`; a static worker per member; laptop plugin via the repo marketplace; CI on 3 OSes | Accepted |

## 7. Risk and failure-mode review

**Risks**

| Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|
| LinkedIn restricts a member's account | Low–medium (residential IP, caps) | Severe | Shared action budget, pacing, S7 auto-pause, LinkedIn-free discovery first, member signs in themselves | Policy, ADR-0005 |
| `claude -p` stops accepting member tokens (`--bare` becoming the default) | Medium | High | Pinned Claude Code version, token check at startup (doctor), API-key driver as a fallback | ADR-0001 |
| Cost per application exceeds T7 | Medium | High | Clean per-member config, tool-less or minimal runs, tier-1 adapters, cheap models for classification, turn caps | Spine, ADR-0003 |
| Unplanned submit on an unknown portal | Low–medium | Medium | Submit gate rules; the BF2 backstop prevents duplicates; tighten rules if seen | ADR-0005 |
| Prompt injection from a page or email | Low–medium | Severe → contained | No general tools, domain pinning, allowlisted send, tool-less reading runs, secrets never in context | ADR-0007 |
| Google removes app passwords | Low–medium | High (email features) | Gmail OAuth connector via X3 with one verified project | ADR-0006 |
| DBOS + SQLite not production-ready | Low–medium | Medium | Spike; Postgres option; fallback custom spine | ADR-0003, 0009 |
| Home server outage | Medium | Medium | Crash recovery, catch-up window, optional UPS, hybrid if more than 1 in 10 windows are lost | ADR-0002 |
| Server secrets exposed (root or disk theft) | Low | Severe | Envelope encryption, separate key backup, disk encryption recommended, audit log; documented TM6 limit | ADR-0007 |
| Portal UI changes break adapters | High (ongoing) | Low–medium | Tier-2 fallback, degraded-adapter detection (R4), status matrix (X7), learning loop | ADR-0005 |

**Critical flows: what if a dependency fails?**

| Flow | Dependency down or slow | Returns garbage | 10× traffic |
|---|---|---|---|
| Apply | Portal or LinkedIn down → retry with backoff (BF9), then park. Claude down → spine pauses the queue, resumes later | Confirmation not detected → `unknown`, re-check before any retry, never resubmit blindly | Caps stop it; the queue limits concurrency |
| OTP | Gmail down → 2 reads, then park "needs code" | Wrong code → one retry from the next email, then park | n/a (≤ applications) |
| Outreach | Provable SMTP failure → retry once (same idempotency key and Message-ID), then mark failed. Connection lost after sending → `uncertain`, never resent | Bounce spike → auto-pause (S6) | Daily cap |
| Monitor | IMAP or LinkedIn down → next scheduled check; no data loss (deduped by ID) | Misclassification → QA3 eval gate; offer, interview and assessment favour recall | Batches, cheap model |
| Scheduling | Server off → missed window caught up next time; workflows resume (DBOS) | Corrupt database → nightly backup restore | Members spread over the window |
| Tokens | Member's Claude token invalid or expired → that member's runs park, alert sent; others unaffected | n/a | Per-member limits, not pooled |

## 8. Before the build: spikes that verify the architecture

| # | Spike | Pass condition | If it fails |
|---|---|---|---|
| S1 | DBOS on Python + SQLite | 6 checks from ADR-0003 (restart-safe sleep, per-member concurrency, schedules, kill-9 resume, 3 OSes) | Custom spine (ADR-0003 option A) or Postgres |
| S2 | Headless Claude Code with a member `setup-token`, clean config, engine MCP over HTTP | One application completes within T7; 3 members in parallel stay isolated | API-key driver; revisit ADR-0001 |
| S3 | Worker browser: CDP + persistent profile + noVNC LinkedIn sign-in | Sign-in survives a restart; session reused by the engine | Revisit ADR-0005 sign-in |
| S4 | Submit gate + BF2 on 3 unknown portals | Gate refuses raw submit; confirmation detected | Tighten rules; more tier-1 adapters |
| S5 | Tailscale serve identity headers → console login; Funnel only on the webhook path | Member identified without a separate login; nothing else public | Built-in login with TOTP |
| S6 | Laptop plugin mode | One application with `/login` on macOS, Windows and Linux | Fix the packaging (ADR-0011) |

**Spike status after the offline build (30 November 2026).** No `docs/spikes/Sx.md` reports exist yet. The build checked what it could without real accounts:
- **S1, partly verified (macOS only).** Real DBOS 3.7 on SQLite holds the per-member LinkedIn limit (1) and the server limit (3) across 4 members. A `kill -9`-style crash (`os._exit(9)`) resumes without redoing a finished step. Schedules register with each member's time zone. Not verified: durable sleep (not used), schedules actually firing on the clock, Windows and Linux, and Postgres.
- **S4, verified on the testbed only.** On the testbed, the gate refuses submit-like controls and Enter, `submit_application` is the only submit path, the BF2 backstop catches the hidden-submit "Next", off-domain navigation and typing are refused, and confirmation is detected. Real unknown portals are still to do. A dry run now stops before the first step post, so a real-portal dry run checks only step 1 of a multi-page form.
- **S2, S3, S5 and S6 need real accounts or hardware.** They are on the manual live checklist in the build report. S6's pass condition changes: laptop job runs use a stored `setup-token`, not `/login` (§10).

The detailed stage plan, tasks, test strategy and estimates are in [`implementation-plan.md`](implementation-plan.md).

**Build order after the spikes** (sequencing, not phased releases):
1. Engine core: store, policy, spine.
2. Tailor + ATS loop.
3. Browser tiers + LinkedIn Easy Apply + top ATS adapters.
4. Gmail connector (OTP, monitor).
5. Console + notifications.
6. Collector + outreach.
7. Server packaging + laptop plugin.
8. Evals and CI hardening.

## 9. Open items
- None at the architecture level. Implementation details are settled during the spikes and the build, and changes to locked requirements go through `requirements.md` §12.
- The build's open gaps and the manual live checklist are in [`build/BUILD_REPORT.md`](build/BUILD_REPORT.md).

## 10. Build notes: where the build deviates (30 November 2026)

The decisions above stand. These are the deviations that change the picture on this page. The details are in each ADR's "Build notes" section.

| Area | What was built instead | ADR |
|---|---|---|
| Laptop driver | No separate plugin driver with per-job subagents. Laptop mode runs the server's `ClaudeCodeDriver` locally with a stored `setup-token`. The plugin is a conductor (CLI commands, console, a read-only stdio MCP server `snoozehire mcp serve`). `.mcp.json` runs the installed command, not `uvx snoozehire mcp` | [0001](adr/0001-orchestration-model.md), [0003](adr/0003-agent-architecture-layers.md), [0011](adr/0011-packaging-and-deployment.md) |
| Engine process | `snoozehire console serve` is the engine's long-running process (and the engine container's command). It starts the MCP tool server, the DBOS spine, every member's schedules and a maintenance timer (keep-awake, retention, digest, sheet sync) | [0001](adr/0001-orchestration-model.md) |
| Queues | DBOS 3.7 rejects deduplication on partitioned queues. The spine enforces one active workflow per opportunity itself. One queue: server limit 3, one LinkedIn job per member; the "≤2 other portals per member" sizing note is not enforced. The DBOS app version is pinned (`snoozehire-spine-1`) | [0001](adr/0001-orchestration-model.md) |
| Public webhook | The WhatsApp webhook is a separate ASGI app on its own port (8767). Tailscale Funnel points there; the console has no `/webhooks` route in any mode | [0008](adr/0008-console-and-notifications.md) |
| Submit gate | Stricter than decided in most places: same-document links, containers, iframes, frameless requests, redirects off the pin, tenant pinning on multi-tenant ATS hosts, answer provenance for tier-2 typing, and OTP target shape. One relaxation: a `type=submit` control whose whole name is a plain step ("Next", "Continue", "Verify code") may be pressed outside a review step. A dry run sends no step at all. The BF2 backstop consumes the key with `record_performed` | [0005](adr/0005-browser-and-submit-gating.md) |
| Mail | The caller (outreach, notifier) authorises each send; the connector refuses any non-deterministic Message-ID. OTP reads are gated twice (browser and connector). OTP mail must pass DMARC or aligned DKIM, read from a trusted `Authentication-Results` header. Only a provable SMTP failure is retried; an uncertain send is never resent | [0006](adr/0006-gmail-access-and-otp.md) |
| Storage | The profile, fact bank, Q&A bank, resume artifacts and provenance are versioned files under `<data_dir>/members/<id>/`, not SQL tables. Resume tracks live in the member's config. Postgres is coded but untested (no nightly Postgres CI yet) | [0009](adr/0009-data-model-and-storage.md) |
| Notifications | Email alerts go through the policy layer as self-notices; safety alerts (kill switch, pause, invalid token) pass the kill switch they report. WhatsApp is gated by the notification dispatcher, not the policy service | [0007](adr/0007-security-model.md), [0008](adr/0008-console-and-notifications.md) |
| Server CLI | `snoozehire server member add/remove/list`; `update` pulls and pins images before it stops, backs up and migrates | [0011](adr/0011-packaging-and-deployment.md) |
| CAPTCHAs (20 Dec 2026) | The BF5 handoff no longer covers CAPTCHAs or bot walls: the member is never alerted to solve one. `browser/walls.py` marks a CAPTCHA on a sign-in or create-account form (`FORM_CAPTCHA_PREFIX`); `spine/cooldown.py` `to_skip` and the apply run's job selection skip those jobs at once, and skip a site's parked CAPTCHA and bot-wall jobs once it has more strikes than rests. Other checks keep the cool-down. Requirements change log, 20 Dec 2026 | [0005](adr/0005-browser-and-submit-gating.md) |
