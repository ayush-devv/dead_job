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

- **Step-advance submits are allowed (decision 4 relaxed).** `BrowserSettings.allow_step_advance_submit` is True by default. `act` may press a `type=submit` control whose *whole* name is a plain forward step (Next, Continue, Save and continue) or the OTP step's own button (Verify, Verify code) outside a review step, because classic multi-page forms post every step. Since review round 2, Back, Edit, Change, Upload, Attach and Resend code no longer qualify: as `type=submit` controls they post the form too, so they are refused. These are still refused:
  - names with submit, apply, send, finish or complete;
  - every forward button on a review step.

  The BF2 backstop runs after every `act`. Set the option to False for the literal rule.
- **Stricter than the ADR:**
  - CHECK and UNCHECK are gated like CLICK.
  - Labels pointing at a submit control count as submit-like.
  - Strong names ("Submit", "Submit application") are refused anywhere.
  - Weak names (apply, send, done, confirm) count inside a form or dialog.
  - OTP send and verify buttons are exempt only as themselves: a name that also says submit or apply ("Verify email and submit application", "Confirm phone number and apply") is submit-like (review round 2).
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

## Review notes (review round 1, browser fixes)

- **The BF2 backstop is change-based.** It used to switch off for the whole session when the landing page already looked submitted. A "Thanks for applying!" footer or `?applied=1` in a post-supplied link was enough. Now `ConfirmationTracker` remembers every confirmation URL and visible text line already seen, and counts only a new one, after each `act`, in `observe` and while `submit_application` waits. FAQ wording ("Once your application is submitted, ...") is not a confirmation. A landing page that already looks submitted is not parked, because a JD footer would park every job.
- **Pinned iframes count.** Page state, the backstop, the wall markers and the review-step rule read the main frame and every pinned child frame (Greenhouse embeds, iCIMS iframes). Rule 3 uses the headings of the frame that owns the target, plus the main frame's.
- **What counts as a control.** Links are gated when their `href` is same-document (`#`, empty, `javascript:`) or they sit inside a form or dialog. `role=button` is gated even with an `href`. So are scripted elements (an `onclick`, or their own pointer cursor). An ordinary "Apply now" link to another page stays navigation.
- **Container clicks.** `act` refuses click, check and uncheck on forms, dialogs, groups, radiogroups, headings and alerts. Every click goes through one helper, which:
  - classifies the element at the actual click point (`elementFromPoint`);
  - classifies every control inside the target;
  - clicks at exactly that point.
- **Dry-run write guard (H4).** In a dry run the session aborts:
  - every non-GET request outside an act;
  - every form post (non-GET navigation) during an act;
  - every write a click on a control makes (form post or XHR).

  Only a field action's own XHR (autosave while typing, an upload) still goes out. Review round 2 removed the step-button exception and the `dry_run_blocks_writes` switch: a "Next" that finishes the application (the testbed's hidden submit) could really submit during a dry run, and a run held for approval (H6) runs as a dry run. Now no step is ever sent: the run stops at the first step it would send and reports `ready` with that page (`GatedSession.dry_run_stop`). A real-portal dry run therefore checks the first step only.

## Review notes (review round 2, browser fixes)

- **Frameless requests fail closed (S3, H4).** A service worker's requests and a popup's first navigation have no frame. The gate used to let them through unchecked; now it treats them as its own: pinning (a frameless navigation counts as top-level), the `live` switch, the closed-gate submission block and the dry-run write block all apply. The runtime creates its contexts with `service_workers="block"`; in CDP mode, where the worker's context already exists, every gated page sets `Network.setBypassServiceWorker` (with `Network.enable`) on its own CDP session.
- **Redirects off the pin (S3, BF2).** Routes never see the hops of a redirect, so a pinned URL that redirects elsewhere committed an unpinned page. Now the main frame is checked after every `goto`, act, popup adoption and state read (and on `framenavigated`): an unpinned page is left at once for `about:blank`, `goto` raises `DomainNotAllowed` (the session factory parks the job), and `act` is refused with `off_domain_navigation`. Only pinned http(s) documents can show a confirmation to the backstop, the submit wait or the evidence. **Deviation:** the finding proposed fetching top-level navigations with `route.fetch(max_redirects=0)`; that sends every navigation through Playwright's own HTTP client instead of Chromium's network stack (a different TLS and HTTP fingerprint, a bot-wall and S7 risk, and a POST could be sent but not seen), so the backstop is used instead. Residual: the unpinned page loads briefly before it is left; nothing on it is read, trusted or acted on.
- **Answer provenance (QA1, S2).** In a tier-2 run, `act` refuses a typed value, a chosen option or a ticked box that cannot be traced to the member's contact details or an answer `lookup_answer` gave in this run (`browser.values.KnownValues`, new `GateRefusalCode.UNTRACED_ANSWER`). The run then parks as `needs_answer`. The parts of the member's name and the country code match only a whole typed value, never a word inside an option or a box label. Plain consent boxes ("I agree to the privacy policy") may be ticked. Matching is by value: once a run was given "Yes", any "Yes, ..." option is traceable. Tier-1 adapters fill from the answer provider directly and are not traced.
- **OTP targets (B4, SEC1).** `fill_otp` types a code only into a single short input (`autocomplete=one-time-code`, or a one-time-code label on a numeric or at most 10-character input; "PIN code", "ZIP code", "Referral code" are not one), never a textarea or rich-text box, and only on a page that asks for a code or link. Password-reset and sign-in alert mails never supply a code. Residual: plain sign-in code mails stay usable, because portal sign-in (B5) needs them.
- **BF2 backstop durability (R1, A8).** The company cap is charged with the raw company name (the policy normalises it and falls back to the lower-cased name), so non-Latin names no longer make the backstop or the gated submit fail. The lifecycle event of an unplanned submit is recorded even when the key cannot be consumed, and the executors also read the session's own submit status.
- **Pinning is narrower (decision 4).** `pin_all_known_ats_hosts` is now False by default, so only the job's own portal hosts are pinned. Multi-tenant ATS hosts are also pinned to the apply URL's tenant (`hosts.tenant_of`: `jobs.lever.co/<company>`, `<company>.myworkdayjobs.com`...). On another tenant, typing, uploads, credentials, OTP entry and `submit_application` are refused. `submit_application` also checks the target's frame and the form's action (or the button's `formaction`).
- **Secrets in outputs.** Every model-facing string is scrubbed of typed secrets, including URL-encoded forms:
  - `observe` nodes, title and URL;
  - `act` URL and detail;
  - `extract` data;
  - submit details;
  - the trace.

  One-time-code fields and filled password fields show `[secret]`. After a verification link, its token-like parts are masked in URLs.
- **X6 is wired.** After a tier-2 run, `AgentApplyExecutor` writes a proposed adapter (after a submit) or a proposed playbook (after a park) to `<data>/members/<id>/proposals/`. A dry run writes nothing. Proposals are never applied, and a write failure never changes the outcome.
