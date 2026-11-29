# ADR-0005: Browser runtime, LinkedIn sign-in on the server, and gating Submit

- **Status:** Accepted (29 November 2026; the owner said "decide it and close it")
- **Deciders:** architecture partner, under the owner's delegation

## Context
ADR-0003 needs every side effect to go through engine tools, and the browser to have three tiers. Four forces shape this ADR:
- R1 (exactly once), S1 and S7 (LinkedIn budget and account health), TM4 (the member signs in themselves, including 2FA), TM9 (isolation between members), BF1/BF2/BF5.
- Python engine (ADR-0004).
- Claude in Chrome can't block clicks on individual buttons (ADR-0001, fact 6).
- Gating Submit on **unknown** portals is the hardest open problem.

## Decision

1. **One real Chromium browser per member**, in that member's worker container (ADR-0011). It runs **headed in a virtual display (Xvfb)** with a **persistent profile**, so sign-ins survive between runs.
   - The engine drives it over **CDP** (`connect_over_cdp`, Playwright for Python) on the internal network only.
   - Model runs never get browser tools of their own.
2. **LinkedIn and portal sign-in:** the member opens **"Sign in" in the console**, which shows **that member's browser through noVNC** over Tailscale. They log in, including 2FA, from the server's own IP.
   - There's no cookie copying and no stored LinkedIn password.
   - The engine detects when a session has expired and parks the job with a "sign in again" action.
3. **The three tiers:**
   - **Tier 1:** deterministic Playwright adapters for known flows (LinkedIn Easy Apply, Workday, Greenhouse, Lever, Ashby…). They have offline fixtures (X4).
   - **Tier 2:** our own thin **`observe / act / extract`** engine tools.
     - `observe` returns an accessibility snapshot with element refs.
     - `act(ref, action, value)` performs one click, type, select or upload.
     - `extract(schema)` returns structured fields.
     - **We build these in Python instead of putting Playwright MCP behind the engine.** That keeps one runtime and lets the gate see every element.
   - **Tier 3:** park for the member.
4. **The Submit gate**, enforced in code inside `act`:
   - **Form-submitting controls are refused by `act`.** That covers `type=submit` buttons, buttons inside a form whose accessible name matches submit, apply, send, finish or complete, and the final step after a "Review your application" screen. They can only be pressed through **`submit_application(job, ref)`**. Before clicking, that call checks:
     - the idempotency key, caps and kill switch;
     - the ATS-loop outcome;
     - that pre-submit evidence (BF3) has been saved.
   - **Enter is never sent** in form text fields.
   - **There's no JavaScript-evaluation tool.**
   - **Navigation is pinned to the job's domains:** the apply URL's host plus known ATS hosts. Typing is pinned too, so profile data can't be typed into an attacker's page.
   - **Backstop:** after *every* `act`, BF2 confirmation detection runs. If a "Next" turns out to have submitted the form, the opportunity is marked `submitted (unplanned)` and its idempotency key is used up, so it can never be duplicated.
   - **Known ATS hosts:** request interception blocks the submission endpoint unless the submit gate is open.
5. **The LinkedIn budget is enforced where the browser lives.** Every LinkedIn navigation or action passes through the engine, which counts it against the member's daily S1 budget, adds normal pacing (rate limiting, not evasion), and pauses on warning pages (S7).
6. **Learning loop (X6):** a tier-2 success saves its action trace and proposes a tier-1 adapter as a reviewable diff. Nothing is applied automatically.

## Options considered (summary)
| Option | Why not chosen |
|---|---|
| Claude in Chrome | No per-element control; off when Claude Code runs on a `setup-token` |
| Playwright MCP behind the engine | Adds Node. The proxy would have to map refs back to elements to gate Submit: complex |
| Autonomous browser agents (Browser Use, Skyvern) | They bring their own model loop (API keys) and can't guarantee a single submit |
| Headless only, with copied cookies | LinkedIn can re-verify sessions that move between devices. 2FA needs a real window |

## Consequences
- **Good:**
  - Exactly-once holds even on unknown portals: by the gate when it recognises Submit, and by the backstop when it doesn't.
  - Sign-in is done by the member, from the server's own IP.
  - The engine counts every LinkedIn action.
  - Data can't be typed into off-domain pages.
- **Bad:**
  - We build and maintain the tier-2 tools and the submit-detection rules.
  - A headed browser per member uses about 0.5–1 GB of RAM (already in the sizing).
  - On a portal where a non-obvious button submits, the backstop still prevents duplicates, but that submit skips the final pre-submit checks.
- **Spike checks:**
  - `connect_over_cdp` + a persistent profile + noVNC sign-in works in the worker.
  - The gate refuses Submit on 3 unknown portals.
  - BF2 detects confirmation on them.
- **Revisit when:**
  - Tier-2 success on unknown portals stays below about 60% for a month. Then add tier-1 adapters for the most common portals.
  - An unplanned submit happens more than once a month. Then tighten the detection rules.

## Build notes (multi-agent build, integration on 29 November 2026)

- **Step-advance submits are allowed (decision 4 relaxed).** `BrowserSettings.allow_step_advance_submit` is True by default. `act` may press a `type=submit` control clearly named as a step button (Next, Continue, Save and continue, Back/Edit, Verify code, Resend code) outside a review step, because classic multi-page forms post every step. These are still refused:
  - names with submit, apply, send, finish or complete;
  - every forward button on a review step.

  The BF2 backstop runs after every `act`. Set the option to False for the literal rule.
- **Stricter than the ADR:**
  - CHECK and UNCHECK are gated like CLICK.
  - Labels pointing at a submit control count as submit-like.
  - Strong names ("Submit", "Submit application") are refused anywhere.
  - Weak names (apply, send, done, confirm) count inside a form or dialog.
  - OTP send and verify buttons are exempt.
- **BF2 key consumption.** At integration the backstop switched to `PolicyService.record_performed`. It consumes the submit key and counts the budgets even when the kill switch, a pause, autonomy, dry run or a cap would refuse a new submit (R1). The earlier authorise-and-complete approach could be refused by autonomy or the run window under the SQL policy.
- **Incomplete forms.** `submit_application` refuses a form that HTML5 validation would block before it authorises anything, with the new `GateRefusalCode.FORM_INCOMPLETE`. `GateRefusalCode.STUCK` was added for the BF6 repeat guard.
- **Pre-submit evidence.** BF3 pre-submit evidence is captured automatically when it is missing (`auto_capture_pre_submit_evidence`).
- **Domain pinning covers forms (integration).** Typing into a field whose form posts off the pinned hosts is refused with `off_domain_typing`, like typing on an off-domain page (S3). The end-to-end injection test walks the testbed's injected partner form and checks that the gate refuses the link, the typing and the Send button, and that the evil sink records nothing.
- **Adapter location.** Tier-1 adapters live in `engine/src/snoozehire/adapters/` (BUILD_BRIEF section 3; see the ADR-0011 note). The testbed adapter class is `LocalTestbedAdapter`. It recognises `acme-careers.(test|localhost)`, so end-to-end tests serve the testbed as `acme-careers.localhost`, and the testbed's apply route now points at `/jobs/{id}/apply`.
- **Session factory.** `snoozehire.app.sessions.BrowserSessionFactory` keeps one `BrowserRuntime` per member (TM9) and one gated page per job. That page starts on the apply URL, so the wall checks (bot wall, CAPTCHA, sign-in) run at the first `goto` (BF5).
- **One owner for LinkedIn charges.** The module that performs a LinkedIn navigation charges `linkedin_actions_per_day` for it:
  - the gated session for apply navigations;
  - discovery's `PlaywrightPageFetcher` and the collector and inbox readers' `BudgetedLinkedIn` for their own reads.

  Never hand those readers a gated-session page, or every load is counted twice. All of them use the member's one persistent profile (CDP attach in server mode).
