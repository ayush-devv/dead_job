# SnoozeHire Architecture

_Last updated: 2026-11-29 · Status: Draft (2 of ~10 decisions accepted) · Code: [github.com/ayush-devv/dead_job](https://github.com/ayush-devv/dead_job) (public)_

## 1. Goals and scope

SnoozeHire is an open-source job-search agent for software engineers. It finds jobs, tailors a truthful resume per job (with a max-3 ATS loop and a 90% target), applies on LinkedIn Easy Apply and company portals (including email OTPs), emails hiring-post authors who ask for it, and tracks every opportunity across Gmail and the LinkedIn inbox.

It runs **for a small team on a self-hosted server**: each member applies for themselves using their **own Claude Code token**. It also runs **on a laptop** as a Claude Code plugin. Full requirements: [`requirements.md`](requirements.md) (locked v1.0 + change log). Sizing: [`sizing.md`](sizing.md).

Key numbers:

| Area | Numbers |
|---|---|
| Per member | ≤25 applications/day, ≤25 cold emails/day, ≈200–220 LinkedIn page actions/day |
| Model budget per application | ≤15 LLM turns on known portals, ≤3M input tokens, baseline context ≤40k |
| Team server (5 members) | 3 overlapping jobs, ~7 h overnight window, 4 vCPU / 8 GB / 50 GB |

## 2. System context (C4 L1)

```mermaid
flowchart LR
  member(["Team member"]) --> sh["SnoozeHire: team server or laptop"]
  admin(["Team admin"]) --> sh
  sh --> claude["Claude Code, member's own token"]
  sh --> li["LinkedIn"]
  sh --> ats["Company career portals: Workday, Greenhouse, Lever and more"]
  sh --> boards["Job boards and public ATS job APIs, including Naukri"]
  sh --> gmail["Member's Gmail"]
  sh --> posters(["Recruiters and hiring-post authors"])
  sh --> wa["WhatsApp alerts"]
  sh --> gs["Google Sheets, optional sync"]
```

## 3. Containers (C4 L2), provisional

ADR-0001 fixes the shape: **a code engine is the single source of truth, and Claude Code runs one fresh, tool-restricted run per job.** Technology choices inside each box are still open (see §7).

```mermaid
flowchart TB
  subgraph engine["SnoozeHire engine, code"]
    api["Engine API"]
    sched["Scheduler and queue"]
    pol["Policy: caps, budgets, idempotency, kill switch"]
    tools["Scoped MCP tools, one endpoint per job"]
    adapters["Source and portal adapters"]
  end
  web["Web console for members and admin"] --> api
  sched -->|"one run per job"| run["Job run: headless claude -p with skills and playbooks"]
  run -->|"scoped tools only"| tools
  tools --> pol
  tools --> adapters
  adapters --> browser["Engine-owned browser, per-member profile"]
  tools --> mail["Gmail connector"]
  pol --> db[("State store, per member")]
  pol --> vault[("Encrypted secret store")]
  api --> db
  sched --> db
  db --> notif["Notifiers: sheet and WhatsApp"]
  laptop["Laptop plugin driver, local mode"] --> api
```

## 4. Key flow: one application on the team server

```mermaid
sequenceDiagram
  participant S as Scheduler
  participant E as Engine policy
  participant R as Job run
  participant B as Browser
  participant G as Gmail
  S->>E: next job for member M, check caps, budget and kill switch
  E-->>S: job J with an idempotency key
  S->>R: start a fresh claude -p run with M's token and J-scoped tools
  R->>E: read JD, tailor and score, at most 3 loops
  R->>E: fill_form for J
  E->>B: fill fields through the portal adapter
  B-->>E: portal asks for an email code
  E->>G: fetch OTP from expected sender, short window, at most 2 reads
  G-->>E: code
  E->>B: enter code
  R->>E: submit_application for J with the key
  E->>E: reject if the key was already used
  E->>B: click submit
  B-->>E: confirmation page detected
  E-->>R: submitted, evidence saved
  R-->>S: done, with usage report
```

## 5. Decision index

| ADR | Title | Status |
|---|---|---|
| [0001](adr/0001-orchestration-model.md) | Orchestration model: a code engine with a server driver (headless `claude -p` per job, the member's own token) and a laptop plugin driver | **Accepted** 2026-11-29 (pilot gates open) |
| [0002](adr/0002-build-and-run-location.md) | Development on a personal laptop with personal accounts; the team server is a home or office Linux machine reached over Tailscale; folder renamed to `snoozehire` | **Accepted** 2026-11-29 |
| [0003](adr/0003-agent-architecture-layers.md) | Agent layers: no third-party agent framework. Durable-execution spine (DBOS, pending a spike) + Claude Code brain + Skills know-how + tiered browser hands + evaluator–optimizer loop | **Accepted** 2026-11-29 (DBOS spike pending; fallback is a custom spine) |
| [0004](adr/0004-engine-language-runtime.md) | Engine language: Python 3.12+ with `uv` (DBOS, Playwright, MCP SDK, FastAPI, pydantic) | **Accepted** 2026-11-29 |

## 6. Risks (early; a full failure-mode review happens after the core decisions)

| Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|
| Several members' LinkedIn accounts from one server IP get restricted | Low–medium (home or office IP, ADR-0002) | Severe | Residential IP; low caps; S7 auto-pause; fallback is LinkedIn steps on members' laptops | ADR-0005 |
| Home server outage (power or ISP) loses overnight windows | Medium | Medium | H3 resume, catch-up next window, optional UPS; hybrid if more than 1 in 10 windows are lost | ADR-0002 |
| `claude -p` stops accepting OAuth tokens (`--bare` becoming the default) | Medium | High | Pin the Claude Code version, token check at startup, API-key driver as a fallback | ADR-0001 follow-up |
| Cost per application exceeds T7 | Medium | High | Fresh run per job, minimal tools, deterministic adapters, cheaper models for classification; measure in the pilot | Engine |
| Hostile page or email steers a job run (prompt injection) | Low–medium | Severe | Side effects only via engine tools; per-job scoped tools and secrets; isolation between members (TM9) | Security ADR |
| Duplicate submit or email | Low (with the engine) | High | Idempotency keys, confirmation detection (BF2), run locks | Engine |
| Server secrets leak (tokens, Gmail, LinkedIn sessions) | Low | Severe | Encrypted secret store, per-job decryption, HTTPS, 2FA login, audit log (SEC1, SEC4) | Security ADR |

## 7. Open questions (next decisions, in order)

In decision order. ADR numbers are fixed where earlier ADRs already reference them.

1. **ADR-0005: browser runtime, LinkedIn sign-in on the server, and gating Submit on unknown portals.** The hardest open problem. It decides tier 2 (Playwright MCP behind the engine vs our own `observe / act / extract` tools) and per-member browser profiles.
2. **ADR-0009: data model and storage:** per-member records, idempotency keys, an encrypted secret store; SQLite vs Postgres on the server.
3. **ADR-0007: security model:** isolation between members, prompt-injection containment, secrets.
4. **ADR-0006: Gmail access and OTP isolation:** app password vs OAuth, scoped reads.
5. **ADR-0008: web console and notifications:** console UI stack, WhatsApp official API vs alternatives, Google Sheets sync, inbound webhooks on a private server.
6. **ADR-0011: packaging and deployment:** home-server install (container compose on Ubuntu with Tailscale) and the laptop plugin.
7. **ADR-0010: license.** Quick, and worth doing soon, because the repo is already public and we plan to reuse Apache/MIT code.

After these: a full risk and failure-mode review, then a build plan that starts with the spikes (DBOS checks + ADR-0001 pilot gates).
