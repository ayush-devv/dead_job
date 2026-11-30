# ADR-0001: Orchestration model (skills vs code-driven framework)

- **Status:** **Accepted** (29 November 2026). Pilot gates are still open; see Consequences.
- **Date:** 2026-11-29 (revision 2: team server added to scope)
- **Deciders:** project owner (accepted "as proposed"), architecture partner (recommendation)

## Context

How does SnoozeHire run its pipeline? The question is whether **prompts** (skills) or **code** enforce the order of steps, the caps and the exactly-once side effects. And now: how does it run **unattended on a self-hosted team server**, with each member on their own Claude Code token? See `docs/requirements.md` (v1.0 + change log) and `docs/sizing.md`.

Forces:
- **Hard guarantees:** R1 (never submit or send twice), S1 and S6 (caps, including one LinkedIn action budget per member), H7 (kill switch), H3 and H9 (resume).
- **Security:** S3 (prompt-injection containment), SEC1 and SEC4 (secrets), TM9 (isolation between members).
- **Cost:** T5 and T7. Sizing measured a **10× cost swing** that depends only on how runs are organized; fresh context per job is the lever.
- **Team server:** TM1–TM7 (unattended team server, each member's own token, per-member workspaces, parallel across members). TM8 (local laptop mode stays).
- **Runtime:** K1 (runs on Claude Code), IN2 (3 OSes for local mode).
- **Quality:** OS3, OS5 and X4 (CI tests and evals), PR-5 and X1–X5 (contributions as adapters).
- **Evidence `[E]`:** the prompt-orchestrated prototype sent duplicate emails when two runs overlapped, and burned context by running many jobs in one session.

Verified platform facts (official docs, read 2026-11-29):
1. **Headless `claude -p`** supports per-call tool restriction (`--tools`, `--disallowedTools`), isolated MCP config (`--strict-mcp-config --mcp-config`), `--max-turns`, and `--output-format json` with session metadata and a client-side cost estimate. Each call starts fresh unless `--continue` or `--resume` is used. ([headless](https://code.claude.com/docs/en/headless.md), [CLI reference](https://code.claude.com/docs/en/cli-reference.md))
2. **`--bare` "will become the default for `-p` in a future release"**, and bare mode "never reads OAuth credentials". This is a **technical risk** for token-based headless runs (see Consequences).
3. **A plugin** can bundle skills, subagents, commands, hooks and local stdio MCP servers. **Subagents** get "a fresh, isolated context window", a restricted `tools` list and their own model. PreToolUse hooks can deny or modify calls, but match by tool name, so Bash can bypass them. ([plugins](https://code.claude.com/docs/en/plugins/components.md), [sub-agents](https://code.claude.com/docs/en/sub-agents.md), [hooks](https://code.claude.com/docs/en/agent-sdk/hooks.md))
4. **Desktop scheduled tasks** fire only "while the app is open and your computer is awake". Desktop for Linux is beta. A server has no desktop app. ([desktop scheduled tasks](https://code.claude.com/docs/en/desktop-scheduled-tasks.md))
5. **Claude in Chrome** has per-site approval only, with no per-element blocking. It's off when Claude Code runs on an API key or `setup-token`. ([chrome](https://code.claude.com/docs/en/chrome.md))
6. **Anthropic's terms** restrict third-party products from routing requests through users' plan credentials, and Agent SDK products must use API keys. **The owner decided (29 November 2026) to proceed for own and team use, each member with their own token.** It's recorded here as an accepted owner decision, not a blocker.

## Options considered

- **A. Skills only (prompt-orchestrated):** a plugin of skills, playbooks and helper scripts. The model follows instructions and keeps state in files. This is the prototype's approach.
- **B. Plugin driver:** a code engine (local MCP server) plus a conductor skill plus a fresh subagent per job, inside an interactive or desktop-scheduled Claude Code session.
- **C. Server driver:** a code engine whose **scheduler launches one headless `claude -p` run per job**. Each run:
  - uses **that member's token**;
  - gets a minimal `--tools` list;
  - gets an `--mcp-config` that exposes **only that member's and that job's** engine tools;
  - has `--max-turns` set from T7;
  - returns JSON output for usage accounting.
- **D. Agent framework or Agent SDK app** (LangGraph, CrewAI, AutoGen, Claude Agent SDK). It calls the model outside the Claude Code binary, so it needs **API keys** and pay-per-token billing.

| Criterion (requirement) | A. Skills only | B. Plugin driver | C. Server driver | D. Framework / SDK |
|---|---|---|---|---|
| Exactly-once and caps (R1, S1, S6) | Weak. Prompt-enforced; a duplicate incident already happened `[E]` | Strong with known adapters; unknown portals depend on ADR-0005 + BF2 | Same as B | Same as B |
| Prompt-injection containment (S3) | Weak. One context holds untrusted text and send ability | Strong. Side effects only through engine tools; subagents get no Bash or web | **Strongest.** A separate process per job, with only that job's tools and secrets | Strong |
| Isolation between members (TM9) | None | Weak. One shared session | **Strong.** Process (or sandbox) per member job, scoped MCP endpoint | Strong |
| Unattended team server (TM1, TM7) | No | **No.** Needs an open desktop app per member; no app on a server | **Yes.** It's built for headless, scheduled, parallel runs | Yes |
| Each member's own Claude token, no API key (TM3, T5) | Laptop only | Laptop only (`/login`) | **Yes** (`setup-token` per member) | **No.** API key |
| Cost per application (T7) | Poor (≈$6–8 measured) | Good (fresh subagent context) | **Good.** A fresh process per job, with a tiny baseline when the server runs a clean Claude Code config and only SnoozeHire's tools | Best |
| Local single-user mode (TM8, IN2) | Yes | **Yes** | Possible (same scheduler on a laptop) | Yes |
| Testability and CI (OS3, OS5, X4) | Low | High (engine) | **High** (engine + driver can be tested end to end headless) | Highest |
| Build effort | Lowest | Medium | Medium | High |
| Reversibility | Low | High (engine doesn't depend on its driver) | High | Low |

## Decision (accepted by the owner, 29 November 2026)

**Engine-centric design with two thin drivers on one shared code engine.** In plain words: **code enforces the rules, AI does the judgment, each job gets a fresh context, and the same engine runs on the team server or on a laptop.**

1. **The SnoozeHire engine (code)** is the core. It holds the per-member state machine, queue, scheduler, caps, budgets, idempotency keys, kill switch, adapters, the policy-checked side-effect tools (submit, send, fetch OTP, create account, LinkedIn action counter), and the web console API.
2. **Server driver (C), primary.** On the team server, the engine's scheduler starts **one headless `claude -p` run per job**, using that member's token. Each run gets minimal tools and a per-job MCP endpoint, so it can only act on that member's job. It runs in its own process or sandbox.
3. **Plugin driver (B), secondary.** For laptops (TM8) and development: the same engine as a Claude Code plugin with a conductor skill and per-job subagents, using the user's own `/login`.
4. **Skills and playbooks hold the judgment** in both drivers: tailoring, unknown portals, classification, outreach drafts. They're shared files, so contributors write them once.

**Design rules:**
1. **The engine is the single source of truth.** Drivers only ask "what next?" and report results. If a driver crashes or makes a mistake, the engine state still makes it safe to resume.
2. **Every side effect is an engine tool that checks policy in code.** Prompts and hooks are a second layer only, because hooks can be bypassed through Bash.
3. **Job runs get minimal tools:** no Bash and no generic web fetch. Side-effecting browser actions go only through engine tools. **So the apply path uses an engine-owned browser (Playwright), not Claude in Chrome** (fact 5; finalized in ADR-0005).
4. **The engine doesn't care what drives it.** Its API doesn't assume Claude Code, so an API-key driver (D) can be added later without a rebuild.
5. **Per-job budgets (T7) and per-member isolation (TM9)** are enforced by the engine and the driver, not by prompts.

```mermaid
flowchart LR
  MEM["Team member: web console or WhatsApp"] --> WEB["Web console"]
  WEB --> ENG["SnoozeHire engine: per-member state, scheduler, caps, budgets, policy"]
  ENG -->|"start one run per job"| JOB["Job run: headless claude -p, member's own token, minimal tools"]
  JOB -->|"scoped engine tools: fill, fetch_otp, submit, send"| ENG
  ENG --> DB[("Per-member data and encrypted secrets")]
  ENG --> BR["Per-member browser profile"]
  ENG --> GM["Member's Gmail"]
  LAP["Laptop: Claude Code with SnoozeHire plugin"] -->|"local mode, same engine"| ENG
```

## Consequences

- **Good:**
  - Hard guarantees: no duplicates, caps that hold, a kill switch.
  - A fresh context per job, which targets the measured 10× cost lever.
  - A true unattended team server, with each member on their own token and isolated from the others.
  - One engine for server and laptop.
  - The engine and adapters can be tested headless in CI.
  - Contributors add playbooks and adapters without touching the core.
- **Bad / costs we accept:**
  - We build and maintain an engine, a scheduler, a web console and two drivers.
  - Headless runs depend on `claude -p` continuing to accept OAuth tokens. The docs say `--bare` (no OAuth) will become the default for `-p`. **Mitigation:** pin the Claude Code version on the server, pass an explicit non-bare setting if one exists, check token auth at startup (ON7 doctor), and keep the API-key driver (D) as a fallback.
  - Several members' LinkedIn sessions from one server IP raise the account-restriction risk (sizing §8a). It's decided in the deployment / browser ADR.
  - The owner accepts the Anthropic-terms question for own and team use (fact 6). Plan limits assume "ordinary, individual usage", so per-member caps (S1) and budgets (T7) stay low by default.
  - Containment on unknown portals depends on ADR-0005 gating plus BF2.
- **Revisit when:**
  - `claude -p` stops accepting member tokens. Then switch the server to the API-key driver (D).
  - The pilot shows a per-job baseline context above 40k, or cost above T7.
  - LinkedIn restrictions appear for members on the server. Then move LinkedIn steps to members' own machines.
  - The team grows past about 10 members. Then re-size and revisit isolation (containers per member).
- **Pilot gates** (before "Accepted, verified"):
  1. A headless `claude -p` run with a member's `setup-token` completes one application through the engine's tools, within T7.
  2. Three jobs run in parallel for different members, with isolation checked.
  3. Local plugin mode completes one application with `/login`.

## Challenges raised

- **"Two drivers is over-built."** The engine is most of the work, and both drivers are thin. The server is the owner's primary goal. The laptop mode serves single users and development, and it's nearly free once the engine exists. If budget is tight, build the server driver first.
- **"The model can still skip steps or duplicate them."** It can skip; the engine re-queues. It can't duplicate, because the engine rejects a second submit or send with the same idempotency key.
- **"A job can bypass the engine with Bash or a raw browser click."** Not with a minimal tool list (no Bash or web) and engine-owned browser tools without a raw submit path (ADR-0005).
- **"Why not LangGraph or CrewAI?"** They need an API key per user, but the owner wants each member on their own Claude Code token. D stays a fallback driver.
- **"Why not skills only?"** It fails R1, S3 and T7, and the prototype already hit two of those failures.

## Build notes (multi-agent build, integration on 29 November 2026)

These are deviations reported by the module builds or made at integration. The decision above still stands.

- **One active workflow per opportunity.** DBOS 3.7 rejects deduplication on partitioned queues. `DbosSpine.submit_job` therefore looks for an ENQUEUED, PENDING or DELAYED workflow with the ID prefix `job:<member>:<opp>:` while holding a process-wide lock. This assumes the engine process is the only enqueuer. R1 still rests on the policy idempotency key and the apply step re-reading the state.
- **Pinned application version.** DBOS's application version is pinned to `SPINE_WORKFLOW_VERSION` (`snoozehire-spine-1`) rather than the source hash. Otherwise every engine update would strand unfinished jobs. Bump it only when the step sequence of `JobWorkflow` changes incompatibly.
- **Non-durable tick enqueues.** Scheduled apply ticks choose due jobs inside a DBOS step, then enqueue them from a detached task, because DBOS asserts when a step enqueues. A crash between the two loses only that tick's enqueues, and the next tick picks them up.
- **Queue layout.** There is one job queue with `global_concurrency` = the server limit (3) and `partition_concurrency` = 1. LinkedIn jobs share the partition `<member>:linkedin`; every other job gets its own partition. The sizing doc's "other portals: up to 2 at once per member" is not enforced; only the server limit applies.
- **Domain failures as data.** Steps return domain failures (park, kill switch, pause, skip, retry) as tagged JSON, which the workflow body raises again. Contract exceptions do not survive DBOS replay pickling.
- **T7 and T4.** A refused `policy.record_usage` parks the job. The per-run T4 stop pauses APPLY with `BUDGET_STOP` and returns `stopped`. A transient model failure leaves the job eligible (`RetryLater`, BF9).
- **Driver contract.** `ProcessRunner` and `ProcessResult` now live in `contracts/driver.py`. The laptop uses `AsyncioProcessRunner`. Server mode uses deploy's `SupervisorProcessRunner`, whose `RemoteRunResult` is a `ProcessResult`. `live_driver_for_tests()` gives `pytest -m live` a real driver.
- **Composition root and runtime.** `snoozehire.app.build_engine` wires the real modules into `JobServices`. `snoozehire.app.runtime.EngineRuntime` is started for the lifetime of `snoozehire console serve`, which is also the engine container's command in server mode. It starts the MCP tool server, launches `DbosSpine` on the engine's database with the engine's job-token service, and applies every active member's schedules.
  - The console's "run now" and "resume parked" queue jobs on the spine while it runs, and run `JobWorkflow` inline otherwise (tests, CLI).
  - `engine/tests/e2e/test_runtime.py` applies a testbed job durably through DBOS: one submit, a resubmit skipped, then halt.
- **Closed in the review rounds: scheduled runners for the other modules.** `snoozehire.app.modules.EngineModules` registers a `ModuleRunner` for discovery, the collector, the mail monitor (outreach replies, job mail, ghosting), the LinkedIn inbox and follow-ups (6505a81). Every schedule now does its work.
- **Closed in the review rounds: halt on the kill switch.** Engaging the switch (console, CLI from another process, WhatsApp `stop`) notifies the runtime, which revokes the member's job tokens, kills running `claude` processes (on the worker too) and cancels their DBOS workflows. Every MCP tool call also re-reads the stored switch (26e3d40, 1866f1a).
- **Deviation: no separate plugin driver (decision 3).** Laptop mode runs the same engine and the same `ClaudeCodeDriver` as the server: `snoozehire console serve` hosts the runtime, and job runs call `claude -p` locally with the token from `claude setup-token`, stored in the OS keychain at setup. The plugin is a thin conductor: its commands call the `snoozehire` CLI or open the console, and its `.mcp.json` runs `snoozehire mcp serve`, a read-only stdio server (ADR-0003, ADR-0011 build notes). The user's `/login` serves only the interactive conductor session. A plugin driver with per-job subagents was not built.
- **Integration fixes found by the end-to-end tests:**
  - The `plan` step treats a `dry_run` refusal as a dry run when the member's config says `dry_run`. The SQL policy refuses submit in dry run (H4), and the job used to be deferred instead of prepared and filled.
  - `mark_prepared` links the chosen resume to the opportunity with `OpportunityStore.record_preparation` (C10), which the browser's ATS gate requires.
