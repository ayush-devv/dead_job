# SnoozeHire: Phase 2 sizing (back of the envelope)

29 November 2026. Inputs come from the locked requirements (`requirements.md`), from measurements of the reference prototype `[E]`, and from assumptions `[A]`. Round numbers on purpose. Each section says which number the design is most sensitive to.

SnoozeHire runs locally for **one user**, so "scale" here means **per-user daily volume, model usage, account-safety budgets and disk**, not servers.

---

## 1. Daily funnel per user (what the caps imply)

| Input | Value | Source |
|---|---|---|
| Application cap | 25 / day (all sources combined) | S1, T1 `[A]` |
| Eligible after screening (A4, LOC, BF13–15) | ~38% of new listings | `[E]` prototype skip rate |
| New, not seen before (dedup, X8) | ~60% of listings returned | `[A]` |
| Listings per LinkedIn results page | 25 | `[A]` verify per source |

**Listings needed per day** = 25 ÷ (0.38 × 0.60) ≈ **110 listings**, which is about **4–5 LinkedIn result pages**, spread over the user's searches.

So the "number of pages" setting (A2) should be **suggested from the caps**:

`pages ≈ ceil(daily_cap ÷ (25 × new_rate × eligible_rate))`

The user can override it. Setting more pages than this only spends LinkedIn activity on jobs that the cap will never let us apply to.

**LinkedIn activity per day (the account-risk number):**

| Activity | Page actions / day |
|---|---|
| Search result pages | ~5 |
| Opening JDs (after pre-screening on card title, company and location, which drops about half `[A]`) | ~55 |
| Easy Apply flows (if all 25 go through LinkedIn, ~5 steps each) | ~125 |
| Post collector (D1): 1 scan of ≤100 posts | ~10–20 scroll/search actions |
| Inbox monitor (E4): 2–4 checks | ~10 |
| **Total** | **≈ 200–220 LinkedIn page actions / day** |

> **Sensitivity #1: LinkedIn actions per day.** LinkedIn doesn't publish its limits, so the number is unvalidated. The design should treat this total, not just the application count, as the budget S1 enforces. It should also move discovery to LinkedIn-free sources (BF21 job-alert emails, BF22 public ATS boards, BF16 boards) wherever possible.

---

## 2. Tailor and ATS loop

| Input | Value | Source |
|---|---|---|
| Jobs capped below 90 by genuine gaps | ~50% | `[E]` §9 of the requirements |
| Iterations, capped jobs (C7 stops early) | 1 | C7 |
| Iterations, other jobs | 1–3, average ~2 | `[A]` |
| **Expected iterations per application** | **≈ 1.5** | |
| Deterministic scorer (BF18) | no LLM cost | BF18 |
| LLM recruiter rubric (C4), per iteration | ~10k input + ~1k output tokens | `[A]` |
| Tailoring, per iteration | ~8k input + ~2k output tokens | `[A]` |

The loop costs about **30k tokens per application**. That's small next to the browser work (§3).

---

## 3. Model usage per application (measured)

Measured from the reference prototype's Claude Code transcripts. Everything ran on Opus 5.5. The dollar figures are **API-equivalent**: they show how fast usage accrues, not a bill. Pro and Max subscribers don't pay per token.

Prices (Opus 5.5): input $4/M, output $20/M, cache read $0.20/M, cache write $5/M (5-minute TTL) or $8/M (1-hour TTL).

| Run style | LLM turns / application | Input tokens / application (≈99% cache reads) | Output / application | API-equivalent / application |
|---|---|---|---|---|
| **One long session working through many jobs** | ~50 | **~21–27M** | ~30–36k | **≈ $6–8** |
| Short sessions (few jobs each) | ~5–28 | ~0.8–4.7M | ~5–25k | **≈ $0.7–0.9** |

*Caveat:* "application" here means a job workspace that was tailored. Some of those were blocked or prepared, not submitted, so the cost per *submitted* application is somewhat higher. The short sessions may also include fewer full form fills.

**Why there's a 10× gap: context piles up.**
- In the long session, each turn re-read about **520k tokens** of history from earlier jobs.
- Even short sessions carried a **~145k-token baseline per turn**: Claude Code's system prompt, every MCP server and skill installed on the machine, and the tool schemas.
- Most turns were browser steps: page JavaScript, screenshots, clicks, navigation.

> **Sensitivity #2: tokens per application.** It spans 10× depending only on how the run is organized. At 25 applications a day, that's **≈ $18–20/day API-equivalent with fresh context per job, vs ≈ $150–200/day in one long session.** This number decides whether "works on Pro" (T5) is achievable.

**Design budget (proposed as T7):**

| Per application | Budget |
|---|---|
| LLM turns on a portal with a known adapter | ≤ 15 |
| LLM turns on an unknown portal | ≤ 40, then park |
| Input tokens | ≤ 3M (mostly cache reads), baseline context ≤ 40k |
| Output tokens | ≤ 25k |
| API-equivalent | ≤ $0.75 on Opus 5.5 everywhere; ≈ $0.30–0.40 if browser steps move to Sonnet 5.5 and classification to Haiku 5.5 |

**Daily total at the cap** ≈ 25 × $0.40–0.75 ≈ **$10–19/day API-equivalent**, plus negligible extras:

| Extra | Usage | API-equivalent |
|---|---|---|
| Collector: 100 posts × ~1.5k tokens, Haiku 5.5 | ~150k tokens | ≈ $0.02 |
| Email monitor: ~50 emails × ~2k tokens, Haiku 5.5 | ~100k tokens | ≈ $0.01 |
| Outreach drafts: 25 × ~6k tokens | ~150k tokens | ≈ $0.5 on Opus |

> **Plan fit can't be computed from here.** This sizing doesn't use any published Pro/Max limit in tokens. **Validate with a pilot:** run 5 applications on a Pro account and check how much of the plan's usage window they consume. Then set the default daily cap so a Pro user stays inside it.

---

## 4. Time (the "snooze" window)

| Input | Value |
|---|---|
| Median time per application | ≤ 10 min (T6) `[A]` |
| 25 applications, one at a time | **≈ 4 hours of machine time / day** |
| Parallelism | LinkedIn: 1 at a time (S1). Other portals: up to 2 at once `[A]` |

This fits an **overnight window**, which matches the name. But local runs need the machine awake (K4). So the design needs a **run window plus keep-awake** on macOS, Linux and Windows, and a resume after sleep (H3).

---

## 5. Disk

| Item per application | Raw | With a retention policy |
|---|---|---|
| Resume PDF (+ DOCX) | ~50–100 KB | ~50–100 KB |
| Screenshots (BF3) | 5 × ~250 KB PNG | 2 kept (confirmation + any error), WebP ~80 KB each |
| Saved page | ~0.5 MB | gzip ~80 KB |
| JD + JSON records | ~20 KB | ~20 KB |
| **Total** | **~1.8 MB** | **~0.3 MB** |

| | Raw | With retention |
|---|---|---|
| Per day at the cap | ~45 MB | ~8 MB |
| Per year | **~16 GB** | **~3 GB** |

The opportunity database itself stays under 100 MB a year. **An evidence-retention policy is needed** (proposed as PV6): keep the confirmation and error screenshots, compress the rest, and delete step traces after N days.

---

## 6. Mail and polling

| Flow | Rate | Notes |
|---|---|---|
| OTP fetch (B4, BF4) | ≤ 2 reads per form: at about +20 s and +60 s after the request | IMAP search scoped to sender and time |
| Email monitor (E3) | Every 30–60 min during the active window | Uses the same IMAP connection, read-only |
| Outreach send (O4) | ≤ 25/day, 45–90 s apart | ~30 min total |
| LinkedIn inbox (E4) | 2–4 times a day | Counted in the §1 LinkedIn budget |

---

## 7. What the design is most sensitive to, ranked

1. **Tokens per application** (10× swing measured) → keep context small and fresh per job, use deterministic portal adapters, cheap models for classification.
2. **LinkedIn actions per day** (limit unknown, risk is severe) → one shared budget across every module, and discovery from LinkedIn-free sources first.
3. **Eligible-listing rate** (~38%) → better search targeting and pre-screening on cards cut both of the above.

Everything else (disk, mail, the opportunity database) is small.

---

## 8a. Team server (TM, added 29 November 2026)

Assumption `[A]`: **5 members**, each at the 25-applications-a-day cap.

| Quantity | Estimate |
|---|---|
| Machine time | 5 × ~4 h = **~20 h/day** if run one after another, so runs must overlap across members |
| Overlapping jobs | **3** → an overnight window of about 7 h |
| Memory per running job | ~1–1.5 GB (headless Chromium ~0.5–1 GB, Claude Code process ~0.3–0.5 GB, engine) |
| Server | **4 vCPU, 8 GB RAM, ~50 GB disk** (3 overlapping jobs + web console + database + OS). Disk grows ~3 GB per member per year with PV6 |
| Model usage | Each member's own token carries their own ~$10–19/day API-equivalent load (§3). Tokens aren't pooled (TM3) |
| Network | Small: pages, PDFs, email |

> **New top risk: several LinkedIn accounts from one server address.** Five members' LinkedIn sessions all coming from one datacenter IP is a classic automation signal. It raises the chance of S7 (warnings and restrictions) for everyone. Proxies and IP rotation are non-goals (evasion), so the real options are:
> - (a) Run the server at home or on an office connection (a residential IP).
> - (b) Keep **LinkedIn steps on each member's own machine** (the local driver) while the server does everything else: ATS portals, email, tailoring, tracking.
> - (c) Accept the risk, with low caps.
>
> This is decided in the deployment / browser ADR.

## 8. Requirement changes this sizing raises (logged in requirements §12)

- **S1 (clarified):** the LinkedIn budget counts *all* LinkedIn page actions across modules, not just applications.
- **A2 (clarified):** pages per search are suggested from the caps (formula in §1); the user can override.
- **T7 (new):** a per-application model budget (turns, tokens, baseline context), with the job parked when it's exceeded.
- **H10 (new):** a run window plus keep-awake on all three OSes.
- **PV6 (new):** an evidence-retention policy (keep confirmation + error screenshots, compress, expire step traces).
