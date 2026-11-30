# ADR-0003: Agent architecture layers: framework vs skills vs newer options

- **Status:** **Accepted** (29 November 2026). The spine choice (DBOS) depends on the 1-day spike; fallback is option A.
- **Date:** 2026-11-29
- **Deciders:** project owner ("Accept, with the 1-day test"), architecture partner (recommendation)

## Context

The owner's open question from day one: *should we use an agentic framework, should we use skills, or is there a more advanced approach on the market?* ADR-0001 fixed the overall shape: a code engine is the source of truth, one fresh headless Claude Code run per job uses each member's own token, and there's a laptop plugin mode. This ADR decides **what each layer inside that shape is built with**.

Constraints that narrow the choice (locked requirements + ADR-0001/0002):
- **The LLM "brain" must be Claude Code with the member's own token** (TM3, T5, ADR-0001). No API keys by default.
- Side effects need exactly-once and code-enforced policy (R1, S1, S3, S6). Runs need recovery and resume (H3, H9).
- There are **durable timers**: a follow-up after 5 days (O5) and "ghosted" after 21 days (E2). There are **schedules** (H1, H10) and **concurrency rules**: one LinkedIn job at a time per member, about 3 jobs per server (S1, TM7).
- Cost per job is capped (T7: ≤15 turns on known portals, baseline ≤40k).
- It runs on a **home server** (ADR-0002), so ops have to stay light.
- Contributions should be easy (PR-5, X1–X7).

**Key insight: "framework or skills" isn't one decision.** An agent system has layers, and the best design picks the right tool for each layer:

| Layer | Job |
|---|---|
| **Spine** | What runs next, retries, timers, schedules, exactly-once, resume after a crash |
| **Brain** | Where model reasoning happens |
| **Know-how** | Instructions and judgment the brain loads (rules, playbooks, rubrics) |
| **Hands** | Actions in the world (browser, mail), each policy-checked |
| **Quality loop** | How output gets checked and improved (the ATS loop) |

## Market scan (November 2026)

| Category | Examples | What it gives | Fit for SnoozeHire |
|---|---|---|---|
| General agent frameworks | LangGraph 1.0, OpenAI Agents SDK, Google ADK 1.0, Microsoft Agent Framework 1.0 (merged AutoGen + Semantic Kernel, GA April 2026), Mastra, Pydantic AI, CrewAI | An agent loop, tool calling, graphs and state, multi-agent handoffs | **Can't be the brain.** They call model APIs directly, which needs API keys (breaks TM3/T5). LangGraph could be the *spine* with nodes that shell out to `claude -p`, but then most of its value goes unused (see the spine options) |
| Multi-agent protocols and "crews" | A2A v1.0 (Linux Foundation), role-based crews, group chat | Agents from different systems or roles talking to each other | **Not needed.** One system with a pipeline-shaped job. Agents debating each other adds tokens and unpredictability |
| Claude-native building blocks | Claude Code **skills**, **subagents**, hooks, **plugins**, **MCP**; headless `claude -p` | Skills: know-how loaded on demand. Subagents: a fresh isolated context and their own model. MCP: tools. Plugins: packaging. A subagent can preload skills (`skills:`), and a skill can run in a forked context | **This is our agent framework.** It runs on the member's own login, and we use its features instead of adding a second framework |
| Claude-hosted agents | Claude Agent SDK, **Claude Managed Agents** (a hosted loop and sandbox, scheduled deployments, *outcomes* graded against a rubric, multi-agent workflows, credential vaults) | The most advanced Claude-native option: Anthropic hosts everything | **Not now.** API-key billing (breaks TM3/T5), and it runs in Anthropic's cloud: a datacenter IP with no access to the home-server browser (breaks ADR-0002). It's a candidate for a future API-key cloud mode for non-LinkedIn work |
| Durable execution | Temporal, **DBOS**, Restate, Inngest, Pydantic AI durable execution | Workflows that survive crashes, exactly-once steps, durable timers and sleep, queues with concurrency limits, cron schedules | **Exactly the spine's job.** Temporal needs its own server cluster, which is too heavy for a home box. DBOS is a **library** backed by Postgres or SQLite with no extra server (per DBOS and LlamaIndex docs) |
| AI browser layers | Playwright (deterministic), Playwright MCP, **Stagehand** (TypeScript `act / extract / observe` primitives on Playwright), **Browser Use** (Python autonomous agent, MIT), **Skyvern** (vision + no-code, AGPL-3.0), computer use (pixels) | From exact scripts to fully autonomous browsing | **Use the pattern, not the products.** Their built-in LLM loops need API keys. The proven pattern is deterministic Playwright first (under 100 ms per action), AI primitives for unknown fields (1–3 s per action), and human help last |

## Decision (accepted): Claude-native agents on a durable spine, with no third-party agent framework

| Layer | Choice | Why |
|---|---|---|
| **Spine** | A **durable-execution library** inside the engine (**DBOS** recommended, pending a 1-day spike) | Durable workflows, exactly-once steps, durable timers (O5, E2), cron schedules (H1, H10), queues with concurrency limits (S1, TM7), recovery after a crash or reboot (H3). It's a library on SQLite or Postgres, so it fits a home server |
| **Brain** | **Claude Code headless**: one fresh run per *step* that needs judgment (tailor, evaluate, fill an unknown portal, classify a post, draft outreach). **Each member gets a clean, isolated Claude Code setup on the server:** their own config directory and token, `--strict-mcp-config` with only SnoozeHire's tools, a minimal `--tools` list, and only SnoozeHire's skills. Nothing is inherited from the machine. Subagents inside a run are **optional**, only for open-ended exploration (for example mapping an unknown portal) | Uses the member's own token. The **clean setup is what makes the ≤40k baseline (T7) achievable**: the measured ~145k came from an inherited environment. It also isolates members (TM9) |
| **Know-how** | **Skills:** portal playbooks, tailoring rules, screening and classification rubrics, outreach style, Q&A answering rules | They load **only when needed**, which keeps the baseline context small (T7). They're markdown, so contributors can add them (PR-5). They work the same in server and laptop mode |
| **Hands** | **Engine MCP tools**, served by the engine process over local HTTP and scoped to one job by a per-job token. **Only the engine touches the database;** runs never write state directly. Browser in **3 tiers:** (1) deterministic Playwright adapters for known portals; (2) AI browser primitives (`observe / act / extract`) for unknown fields or portals, driven by Claude through engine tools. First check whether an existing accessibility-snapshot tool (for example Microsoft's Playwright MCP; verify its license) can sit behind the engine as a gated proxy before building our own; (3) park for the user | Fast, cheap and testable where possible, flexible where not. **On known portals, submit is engine-gated. Gating submit on *unknown* portals is the hardest open problem, and it's solved in ADR-0005**, with BF2 confirmation detection as the backstop |
| **Learning loop** | When tier 2 finishes an unknown portal, the run **proposes a tier-1 adapter or playbook** for review (X6) | Each portal becomes cheaper and more reliable over time: the system "learns" safely |
| **Quality loop** | The **evaluator–optimizer** pattern, **run by the spine, not by an agent**: (1) a tailor run (fresh); (2) a deterministic ATS score in code (BF18); (3) a rubric evaluator run (a separate fresh run, never the tailor); (4) **the spine** decides whether to retry: at most 3 rounds, stop early on genuine gaps, then submit the best version (C5–C7) | "Max 3" and "90%" are hard rules, so code enforces them. A grader that's a separate fresh run can't go easy on its own work (C4). Each step also gets its own T7 budget |

**Principle:** use **workflows (code) for predictable steps, and agents (Claude) only where a step is open-ended**: unknown portals, reading hiring posts, writing outreach, answering new questions.

```mermaid
flowchart TB
  subgraph spine["Spine: durable workflows in the engine, the only writer of state"]
    wf["Job workflow per opportunity"]
    q["Queues: 1 LinkedIn job per member, 3 jobs per server"]
    loop["ATS loop control: max 3 rounds, 90 target, stop early on genuine gaps"]
    score["Deterministic ATS score, code"]
  end
  subgraph brain["Brain: fresh headless Claude Code runs, clean per-member setup"]
    tailor["Tailor run"]
    judge["Evaluator run, separate from the tailor"]
    filler["Apply run for unknown fields or portals"]
  end
  subgraph know["Know-how: Skills, loaded only when needed"]
    sk["Portal playbooks, tailoring rules, rubrics, outreach style"]
  end
  subgraph hands["Hands: engine MCP tools, scoped to one job"]
    det["Tier 1: deterministic portal adapters"]
    ai["Tier 2: AI browser primitives observe, act, extract"]
    side["Gated side effects: submit, send, OTP"]
  end
  wf --> q
  q --> loop
  loop -->|"round n"| tailor
  tailor --> score
  score --> judge
  judge -->|"result back to the spine"| loop
  loop -->|"best version"| det
  det -->|"unknown field"| filler
  filler --> ai
  filler --> side
  tailor -.-> sk
  filler -.-> sk
  ai -->|"success becomes a proposed adapter"| det
```

## Spine options (the real "framework" decision)

| Criterion | A. Custom state machine on SQLite (boring) | **B. DBOS (durable library)** | C. LangGraph (graph + checkpointer, nodes call `claude -p`) | D. Temporal (durable server) |
|---|---|---|---|---|
| Recovering multi-step workflows after a crash or reboot (H3, H9) | Build ourselves (resume from the stored state per opportunity) | **Built in** (step checkpointing, automatic workflow recovery) | Checkpoints per graph step | Built in, the strongest |
| **Exactly-once side effects (R1)** | **Engine idempotency keys + BF2 confirmation**, the same in every option | Same. **Steps are at-least-once:** a step running `claude -p` re-runs after a crash, so side effects still need engine idempotency keys | Same | Same |
| Durable timers (O5 follow-up, E2 ghosted) | **Easy:** a daily query for due follow-ups or ghosted records. Not a real differentiator | Built in (durable sleep) | Needs an external scheduler | Built in |
| Schedules (H1, H10) | A small cron loop | Built in (scheduled workflows) `[verify in spike]` | External scheduler | Built in |
| **Queues with per-member concurrency (S1, TM7)**: DBOS's main real edge | Build ourselves (locks per member + a server-wide limit) | Built in (queues with concurrency limits) `[verify per-member limits in spike]` | No | Built in (task queues) |
| Ops on a home server (TM1) | Lightest | **Light:** a library on SQLite or Postgres | Light (library) | **Heavy:** its own server cluster |
| Fit with a Claude Code brain | Neutral | Neutral (steps call `claude -p`) | Weak: its LLM features go unused | Neutral |
| Testability (OS3) | Good, but all ours | Good (workflows are plain functions) | Good | Good, but heavy test infra |
| Lock-in and reversibility | None | Low–medium (wrapped behind the engine API) | Medium (LangChain ecosystem) | High |
| Languages (affects ADR-0004) | Any | Python, TypeScript (+ other ports) | Python, TypeScript | Many |

**Recommendation: B (DBOS)**, wrapped behind the engine's own interface so it can be swapped out. Its real advantages over A are **queues with per-member concurrency, built-in schedules, and recovery of multi-step workflows**. Timers and exactly-once side effects don't decide it, because A handles timers easily and both need engine idempotency keys. **A is the fallback, and it becomes the better choice if the spike shows per-member concurrency isn't native in DBOS.** A 1-day spike must show:
1. It runs on SQLite (or Postgres in a container) in the language we choose.
2. Durable sleep survives a restart.
3. A queue can limit concurrency **per member** (1 LinkedIn job) and per server (3).
4. Scheduled workflows run.
5. A `kill -9` mid-workflow resumes without repeating a finished step.
6. It works in laptop mode on macOS, Windows and Linux.

## Consequences

- **Good:**
  - Answers the original question with a precise split: **Claude Code is the agent framework, skills are the know-how, durable execution is the spine, and Playwright plus AI primitives are the hands.**
  - Nothing needs API keys.
  - The parts most likely to break in production (retries, timers, concurrency, crash recovery) come from a library instead of being hand-built.
  - Cost falls over time through the learning loop.
  - Every layer is testable on its own.
- **Bad / costs we accept:**
  - A dependency on a newer library (DBOS). Mitigated by wrapping it and by the fallback A.
  - Tier-2 AI browsing is slower (1–3 s per action) and costs tokens. It's limited to unknown portals, with a T7 turn cap.
  - Stagehand needs external LLM providers, so we either put an existing accessibility-snapshot browser tool (for example Playwright MCP) behind engine gating, or build thin `observe / act / extract` tools ourselves. Decided in ADR-0005.
  - Learned adapters need review before they're trusted, which takes human time (X6).
- **Revisit when:**
  - The spike fails one of the 6 checks. Then switch to A.
  - An API-key cloud mode is wanted. Then evaluate Managed Agents for non-LinkedIn work.
  - Anthropic allows subscription use of the Agent SDK. Then consider it as an alternative brain driver.
  - Tier-2 success on unknown portals stays below about 60% after a month. Then add tier-1 adapters for the most common portals first.

## Challenges raised

- **"Isn't LangGraph the industry standard? Why not use it?"** It's strongest when the framework *calls the model*. Here the model must be Claude Code on the member's login. As a pure orchestrator, LangGraph lacks durable timers, schedules and queue limits, which DBOS provides, and it pulls in a large ecosystem.
- **"Multi-agent crews look more advanced."** Advanced ≠ better here. Our work is a pipeline, and crews add tokens and nondeterminism. We still use multiple agents where it pays: the tailor vs the independent evaluator.
- **"Why not just Managed Agents? It's the most capable."** It needs API keys and runs from Anthropic's cloud, against the owner's locked choices (own token, home-server IP). It's kept as a future option.
- **"Why not let an autonomous browser agent (Browser Use / Skyvern) do everything?"** Slower, costlier, less predictable, and it can't guarantee a single submit. Skyvern is also AGPL. Tiered hands give the same reach on unknown portals with code-enforced safety.

## Sources (read 29 November 2026)
- Agent frameworks: [LangChain: AI agent frameworks 2026](https://www.langchain.com/resources/ai-agent-frameworks), [dev.to field guide](https://dev.to/moksh/picking-an-ai-agent-framework-in-2026-a-python-and-typescript-field-guide-20o8), [AWS: nine frameworks compared](https://dev.to/aws/nine-agent-frameworks-compared-with-data-and-code-2imh)
- Durable execution: [DBOS](https://dbos.dev), [DBOS vs Temporal](https://dbos.dev/compare/dbos-vs-temporal), [LlamaIndex + DBOS (SQLite)](https://developers.llamaindex.ai/python/llamaagents/workflows/dbos/), [Durable execution compared (HackerNoon)](https://hackernoon.com/durable-execution-for-ai-agents-langgraph-dbos-inngest-and-temporal-compared)
- Browser layers: [Stagehand vs Browser Use vs Playwright (dev.to)](https://dev.to/alexcloudstar/ai-browser-agents-in-2026-stagehand-vs-browser-use-vs-playwright-38ob), [Browser Use vs Stagehand vs Skyvern (Massive)](https://www.joinmassive.com/blog/browser-use-vs-stagehand-vs-skyvern-choosing-an-agent-browser-framework)
- Claude-native: [Claude Code features overview](https://code.claude.com/docs/en/features-overview), [Skills explained](https://claude.com/blog/skills-explained); Managed Agents capabilities per the Claude API reference
- Vendor-written comparisons are treated as claims, not benchmarks.

## Build notes (multi-agent build, integration on 29 November 2026)

- **The MCP tool registry is complete.** `snoozehire.app.build_engine` registers a handler for every `ToolName`:
  - spine: `get_job`, `park_job`;
  - browser: `observe`, `act`, `extract`, `fill_credential`, `fill_otp`, `submit_application`, through `RunSessionProvider` over `ActiveRuns`, so a handler reaches only its own run's gated session (TM9);
  - resume: `lookup_answer`;
  - outreach: `send_email`, through `MemberSendEmail`, one sender per member, with the mailbox chosen by the token's member.

  `engine/tests/e2e/test_wiring.py` proves the registry covers every tool name and that tokens scope it.
- **Tier 1 records outcomes the way tier 2 does.** `AdapterApplyExecutor` now wraps the gated session in `RecordingSession`. A BF2 backstop hit, or the adapters' `SubmittedDuringFill`, decides the outcome (`submitted_unplanned`), whatever the adapter reports afterwards.
- **Session factory.** The browser session factory (`snoozehire.app.sessions.BrowserSessionFactory`) opens each job's gated page on its apply URL. Tier-1 adapters and tier-2 runs both start there, because a model run has no navigation tool.
- **The conductor's stdio MCP server (review fix).** `snoozehire mcp serve` (`snoozehire.mcp.conductor`) is the plugin's MCP server. The interactive conductor has no job token, so it exposes only read-only tools for one member: `status` (kill switch, pauses, budgets) and `parked_jobs`. It never migrates or writes the database, never opens the vault or a browser, and none of the job tools are reachable. The plugin's `.mcp.json` runs the locally installed `snoozehire mcp serve`, not `uvx snoozehire mcp`, so nothing is resolved from a package index when a session starts (supply chain). `engine/tests/spine/test_conductor_mcp.py` starts the real command and completes `initialize`, `tools/list` and `tools/call` over stdio.
- **Module notes not tied to another ADR:**
  - **LOC5:** an unknown location is stored as `screened_skipped` with park info `location_unknown`, not as eligible-and-parked. Resuming it re-screens it.
  - **A2:** both core's config loader and `discovery.pages.suggest_pages` implement the page suggestion. Run time uses discovery's; the loader's is advisory only.
  - **ON10:** imported history walks the lifecycle with `transition(..., at=<applied date>)`, so `applied_at` is the real date.
  - **BF13 without a profile:** work authorisation is not checked, and a remote job with no known country passes. A country with no recorded authorisation is skipped.
  - **Resume PDF bullets:** the built-in PDF template uses `-` as its bullet character. reportlab's `•` came back from pdfminer as an unmapped glyph and failed the C8 parse check.
  - **Core config dialect (G2):** YAML 1.2-style scalars:
    - only `true`/`false` are booleans, so the country code `NO` stays a string;
    - an unquoted `22:00` stays a string;
    - there are no leading-zero octals;
    - a key written twice is an error.
  - **Run window (H10):** enforced by default for the APPLY module only (`run_window_modules`). The LinkedIn inbox (9/13/18/22 h) and follow-up (10:00) schedules run outside an overnight window.
