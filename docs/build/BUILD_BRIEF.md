# SnoozeHire: multi-agent build brief

This is the single source of instructions for the automated build. It's run by `.claude/workflows/snoozehire-build.js`. Every agent reads this file first.

## How to run it (owner, on the personal laptop)
1. Install `git`, `uv` and Claude Code. Sign in with `/login` on your **personal** Claude account.
2. Clone the repo, set your commit identity for this repo only, and check the clone works:
   ```
   git clone https://github.com/ayush-devv/dead_job snoozehire && cd snoozehire
   git config user.email 255723864+ayush-devv@users.noreply.github.com && git config user.name ayush-devv
   ```
3. Optional: copy the private `docs/private/` folder from the old machine into the clone. It's git-ignored and holds the prototype reference.
4. Start Claude Code in the repo and say: **"Run the snoozehire-build workflow."**
   - Re-run only some modules: "Run the snoozehire-build workflow with args `{"skipFoundation": true, "modules": ["mail", "console"]}`".
   - Continue after an interruption: ask Claude to resume the last snoozehire-build run.
5. It runs 24 or more agents (1 setup, 10 builders in parallel, 1 integrator, 5 reviewers, fixers, 1 reporter). **It never pushes.** Review `docs/build/BUILD_REPORT.md`, then `git push`.

## 0. Ground truth (read before writing code)
- `docs/requirements.md`: the locked requirements, plus the §12 change log. Requirement IDs (A4, R1, S3…) are referenced everywhere.
- `docs/architecture.md`: final v1.0, including the containers, components and key flow.
- `docs/adr/0001` to `0011`: the decisions. **Don't contradict an ADR.** If you have to deviate, say so in your result (`deviations`), and the integrator updates the ADR.
- `docs/implementation-plan.md`: stages, definition of done, test strategy.
- `docs/sizing.md`: budgets (T7) and caps.
- Optional, **private and never committed:** `docs/private/prototype-reference/` holds the owner's earlier prototype scripts and portal playbooks. **Read it for ideas only.** Never copy into the repo the owner's personal data: emails, phone numbers, salary figures, names of companies they applied to, job IDs, dates of their applications.

## 1. Scope of this build
Build **everything that can be built and tested offline**: implementation-plan Stages 0–11, including the code, tests, a test portal and fake mail servers.

**Out of scope** (left as manual live steps, listed in the final report): anything that needs real accounts or hardware.
- Spikes S2, S3, S5 live, and real portal or LinkedIn runs.
- A real Gmail account, WhatsApp Business, Tailscale, the home server, the team pilot.

**Live code paths must still exist.** Gate them behind configuration and `pytest -m live`, which is skipped by default.

## 2. Hard rules for every agent
1. **Stay in your owned paths** (§4). Shared files (`pyproject.toml`, `engine/src/snoozehire/contracts/**`, `engine/src/snoozehire/cli/__init__.py`, CI files) are owned by the Foundation agent. Request changes through `contractChangeRequests` or `dependenciesNeeded` in your result. Don't edit them.
2. **No network in tests** except `localhost`. No real accounts. No real LLM calls: use `FakeDriver` from `contracts/driver.py`.
3. **Every side effect goes through the policy layer** (caps, budgets, idempotency keys, kill switch; R1, S1, S6, H7). Prove it with a test.
4. **Secrets never reach the model or the logs** (SEC1, B4). The engine types OTPs and passwords (`fill_credential`).
5. **Type-checked and tested.**
   - `uv run pyright` must pass in strict mode on your paths.
   - `uv run pytest engine/tests/<module>` must pass.
   - Use a synthetic persona, "Asha Test" (asha.test@example.com), in all fixtures.
6. **Commit in your worktree** to branch `build/<module>`, using `git commit -s` (DCO). The repo-local identity is already set; if `git config user.email` isn't the GitHub no-reply address `255723864+ayush-devv@users.noreply.github.com`, set it repo-locally.
7. **Python 3.12+, `uv`, pydantic v2, SQLAlchemy 2, async where I/O-bound.** Keep functions small and docstring the public APIs.

## 3. Package layout (created by the Foundation agent)
```
pyproject.toml                      # uv workspace root
engine/pyproject.toml               # package "snoozehire" (src layout), console script `snoozehire`
engine/src/snoozehire/
  contracts/     FOUNDATION  pydantic models + typing.Protocols (read-only for modules)
    jobs.py        JobPosting, Opportunity, LifecycleState (E2), identity key (X8)
    adapters.py    SourceAdapter, ApplyAdapter, ApplyOutcome (X1, X2)
    connectors.py  MailConnector, Notifier, SheetSync (X3)
    driver.py      BrainDriver protocol, StepSpec, StepResult, FakeDriver (ADR-0001)
    resume.py      FactBank, Tailorer, Scorer, Evaluator protocols, ScoreReport (C1–C10)
    tools.py       MCP tool names + input/output models (ADR-0003, ADR-0005)
    policy.py      PolicyService protocol, BudgetKind, IdempotencyKey, KillSwitch (S1, S6, T7, H7)
    config.py      Config schema (G1) incl. caps, run windows, locations (LOC), autonomy (H6)
    errors.py      Shared error types (Parked, Blocked, BudgetExceeded, GateRefused…)
  cli/           FOUNDATION  entry point; auto-discovers `snoozehire/<pkg>/cli.py` Typer groups
  store/ vault/ policy/ config/           -> core
  spine/ driver/ mcp/                     -> spine
  profile/ tailoring/ scoring/ render/    -> resume
  browser/ adapters/                      -> browser
  mail/                                   -> mail
  discovery/ screening/                   -> discovery
  collector/ outreach/ inbox/             -> outreach
  console/ notify/                        -> console
  server/                                 -> deploy (server CLI: install/update/member)
engine/tests/<module>/ and engine/tests/fixtures/<module>/
testbed/                                  -> testbed
worker/ deploy/ plugin/ skills/           -> deploy
docs/user/                                -> deploy (quickstart, config ref, adapter guide, safety guide)
docs/security/threat-model.md             -> deploy (SEC2)
```
Portal adapters live in `snoozehire/adapters/` so they can be imported. This realises ADR-0011's `adapters/` folder; the integrator notes it in ADR-0011.

## 4. Modules (one parallel agent each)

| Module | Owned paths | Builds | Requirement IDs |
|---|---|---|---|
| **core** | `store/ vault/ policy/ config/`, `engine/alembic/` | SQLAlchemy models for the ADR-0009 entities, member-scoped repositories, Alembic migrations, envelope-encryption vault (key-encryption key file + per-member data keys; `keyring` backend for laptops), policy service (caps, per-source daily budgets incl. a LinkedIn action counter, T7 budgets, idempotency keys with unique constraints, kill switch + auto-pause triggers, autonomy switches), config loader with validation and page-count suggestion | E1, X8, TM2, IN4, R1, SEC1, TM3, S1, S6, S7, T7, H6, H7, G1, G2, A2 |
| **spine** | `spine/ driver/ mcp/` | DBOS workflows (behind an interface so a custom fallback could replace it): per-opportunity job workflow, **ATS loop control** (max 3, target 90, early stop on genuine gaps, best version, provenance), per-member queue (1 LinkedIn job) + server-wide limit (3), schedules and run windows, crash recovery. `ClaudeCodeDriver` (`claude -p` with a clean per-member config dir, `--tools` limited to engine MCP, `--strict-mcp-config`, `--max-turns`, `--output-format json`, usage capture) + `FakeDriver` wiring. MCP tool server over local HTTP with per-job tokens (member, opportunity, expiry), schema-validated inputs, audit log; tool handlers come from a registry that modules populate | C5–C7, C10, H1, H3, H10, TM7, T4, T7, S3, TM9, ADR-0001, ADR-0003 |
| **resume** | `profile/ tailoring/ scoring/ render/` | Resume import (PDF, DOCX, LaTeX, Markdown) → fact bank with source references. Versioned profile, standing answers, Q&A bank (import/export), country packs (IN/US/UK-EU) with unit converters and work-authorization ordering. JD extraction step spec. Tailor step spec (fact bank only) + **machine fabrication check**. **Deterministic ATS scorer** (keywords/skills/title/sections/dates weighting; list of missing keywords the master resume already has). Evaluator step spec. PDF (built-in ATS template) + DOCX rendering + parse check | ON1–ON5, ON8, ON9, ON11, C1–C4, C8, C9, C11, BF8, BF10, BF12, BF13, BF18, BF19, QA1, QA4 |
| **browser** | `browser/ adapters/` | CDP attach to a persistent-profile Chromium (local headed on a laptop). **Tier-2 tools** `observe` (accessibility snapshot + refs) / `act` / `extract`. **Submit gate** (refuse submit-like controls and Enter in fields; only `submit_application` may submit, after idempotency, caps, kill switch, ATS outcome and evidence checks). Domain pinning. **BF2 confirmation backstop after every act** (marks `submitted (unplanned)` and consumes the key). Evidence capture (BF3, PV6). Posting-open check (BF1). Bot-wall / CAPTCHA → park (BF5). LinkedIn budget counting + pacing + warning detection (S1, S7). **Tier-1 adapters** with HTML fixtures: `testbed`, `linkedin_easy_apply`, `greenhouse`, `lever`, `workday`, `ashby`. Learning-loop proposal writer (X6) | R1, B1–B6, A3–A7, BF1–BF5, BF7, BF11, S1, S4, S7, X2, X4, X6, ADR-0005 |
| **mail** | `mail/` | IMAP/SMTP connector (app password from the vault, `BODY.PEEK`). Scoped OTP fetch (sender + time window, ≤2 reads; the code is handed to the browser by the engine, never returned to the model). Job-mail monitor with prototype-style filter rules → InboxEvent. Classifier step spec (tool-less) + rule-based pre-classifier. Lifecycle updates and action items. **Fake IMAP/SMTP servers** for tests in `engine/tests/mail/fakes/` | M1, M3, M4, B4, BF4, E2, E3, E5, QA3, ADR-0006 |
| **discovery** | `discovery/ screening/` | Source registry. LinkedIn search source (parsed from fixtures, card pre-screen, pages from config). JobSpy boards source (no proxies; blocked vs zero results). Job-alert email source. Public ATS board API source (Greenhouse/Lever/Ashby). Cross-source identity and dedup (X8), ghost/repost observations (BF20), prior-history import (ON10). **Screening:** role family, level, years, stack match (BF15), work authorization (BF13), **location aliases and rules LOC1–LOC7**, salary parsing (BF17), blocklist and bad words (BF14), cooldown and per-company cap (A8) | A1, A2, A4, A8, X1, X8, LOC1–LOC7, BF14–BF17, BF20–BF22, ON10, S1 |
| **outreach** | `collector/ outreach/ inbox/` | LinkedIn post collector (fixtures) + post classifier step spec + routing (link → apply, "email me" → outreach, "DM me" → park) + scam flags. Contact finding (email in the post, or pattern guess) + **Reacher** HTTP client + catch-all handling. Genuineness check. Draft step spec (fact bank only). `send_email` tool handler (allowlist, caps, deterministic Message-ID, bounce pause, suppression), follow-ups (5 days), reply classification. **LinkedIn inbox reader** (fixtures, deterministic extraction, dedup by thread) | D1–D5, O1–O7, E4, S6, BF23, BF24, QA2 |
| **console** | `console/ notify/` | FastAPI + Jinja2 + HTMX. Authentication: Tailscale identity headers (server mode) or a localhost token (laptop mode); CSRF; audit log. Pages: setup wizard (resume upload, roles, cities, salary, Claude token, Gmail app password, LinkedIn sign-in via a noVNC iframe), settings, **monitoring sheet** (filters, CSV/XLSX export, funnel), **Needs attention** (resolve actions), run controls (run now, pause, **kill switch**), admin (members, health). Notifier contract implementations: email digest, **WhatsApp Cloud API** (template sends + webhook with signature verification, registered numbers, fixed commands, no model), one-way **Google Sheets sync via a service account** | TM5, TM6, E6, E7, H7, H8, H9, ON1, ON6, SEC4, X3, ADR-0008 |
| **testbed** | `testbed/` | A standalone FastAPI "Acme Careers" portal for end-to-end tests: multi-step form, résumé upload, email OTP (sent to the fake SMTP), "Review → Submit", **a hidden-submit "Next" step**, a closed-posting page, a **prompt-injection page**, a CAPTCHA page, a bot-wall page, a confirmation page. Also a fixture LinkedIn-like job page and post feed for discovery and collector tests. Scenario docs | X4, S3, BF1, BF2, BF5, R1 |
| **deploy** | `server/`, `worker/`, `deploy/`, `plugin/`, `skills/`, `docs/user/`, `docs/security/` | Worker Dockerfile (Chromium, Xvfb, noVNC, pinned Claude Code CLI, run supervisor with a per-member token) + engine Dockerfile. Compose templates. `snoozehire server install / update / member add / member remove` (generates `.env`, the key-encryption key, compose; backup before update). Laptop keep-awake helper (macOS `caffeinate`, Windows `SetThreadExecutionState`, Linux `systemd-inhibit`). **Claude Code plugin:** conductor skill, commands, `.mcp.json` → `uvx snoozehire mcp`, defence-in-depth hooks, `.claude-plugin/marketplace.json`. **Skills:** portal playbooks (generic; no owner data), tailoring rules, screening/classification rubrics, outreach style. User docs + threat model (SEC2) | TM1, TM8, IN1, IN3, H10, SEC2, SEC3, OS4, L1, X7, ADR-0011 |

## 5. Integration (one agent after the builds)
1. Merge every `build/*` branch into `main`. Resolve conflicts. Apply the contract change requests and dependency requests.
2. Wire the MCP tool registry, the CLI groups, the spine ↔ modules, and the console ↔ store.
3. Add **end-to-end tests** (`engine/tests/e2e/`). These use the testbed and fake mail, with `FakeDriver`, so no real LLM is called:
   - discovered job → screening → tailor + ATS loop (scripted driver outputs) → apply via the `testbed` tier-1 adapter → OTP from the fake mailbox → **exactly one** submit → confirmation detected → evidence saved → lifecycle `submitted`;
   - the **hidden-submit** step is caught by the backstop and produces no duplicate;
   - the injection page is blocked by domain pinning;
   - CAPTCHA → parked;
   - kill switch → stops;
   - caps → refused.
4. Full `uv run pytest` + `uv run pyright` green. CI workflow updated.

## 6. Review lenses (parallel, read-only) and fixes
Lenses:
1. Requirements coverage (every ID in `requirements.md` → code + test, or listed as live-only or missing).
2. Security (S3, SEC1, TM9, gate bypasses, secret leakage, webhook auth).
3. Exactly-once and policy (try to break R1, the caps, the kill switch).
4. Code quality and test gaps.
5. Privacy (no personal data, no secrets, no owner job-search details).

High and medium findings are fixed, then tests re-run. At most 2 rounds.

## 7. Final report
Write `docs/build/BUILD_REPORT.md`, update `docs/architecture.md` if anything deviated, and commit. The report covers:
- what was built;
- test and type-check results;
- a coverage matrix (requirement → status);
- known gaps;
- **the manual live checklist:**
  - S2: `claude -p` with a member `setup-token`, T7 baseline;
  - S3: noVNC LinkedIn sign-in;
  - S5: Tailscale identity;
  - S1 on the real server;
  - real-portal dry runs;
  - the WhatsApp Business setup;
  - the home-server install;
  - the 2-week pilot.
