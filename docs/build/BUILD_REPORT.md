# SnoozeHire build report

_30 November 2026 · branch `main` · built on `d1946ab` (this report is the next commit) · pushed to GitHub; follow-up fixes in §7.0_

## 1. Summary

The automated multi-agent build (`docs/build/BUILD_BRIEF.md`) is finished for everything that can be built and tested offline: implementation-plan Stages 0–11 plus the offline parts of Stage 12 (evals, threat model, user docs).

| Check (as CI runs it, `SNOOZEHIRE_STRICT_CLI=1`) | Result on 30 November 2026 (macOS, Python 3.12.8) |
|---|---|
| `uv run pytest` | **2815 passed, 0 failed, 24 deselected** (the `-m live` tests), 363 s |
| `uv run pyright` (strict, whole repo, pyright 1.1.414) | **0 errors, 0 warnings, 0 informations** |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 593 files already formatted |
| `uv run snoozehire --version` | `snoozehire 0.1.0.dev0` |
| `uv lock --check` | lock file up to date (137 packages) |

Each number above comes from one run on 30 November 2026, with no reruns. The owner's session re-ran all four checks independently on `ece92c9` and got the same results. CI on Windows and Ubuntu had not run when this report was written.

**Where it stands:**
- §5 covers all 174 requirement and constraint IDs in `docs/requirements.md` (K1–K6 included). **148 are done**, 16 are partial, 6 are live-only, 2 are missing (C9, BF26) and 2 are deferred by the requirements themselves (M2, BF27). Many "done" rows still need a live check from §8.
- The code is offline-complete. It has **not** been run against a real account, portal, mailbox, LinkedIn or server. §8 lists the manual live steps.
- The `browser.live` production switch that this report first listed as missing is now in place: `SNOOZEHIRE_BROWSER_LIVE`, `console serve --live`, and the server compose file (§7.0).

## 2. How the build ran

| Phase | Result | Commits |
|---|---|---|
| Foundation | uv workspace, packaging, contracts (`engine/src/snoozehire/contracts/`), CLI auto-discovery, test fixtures and network guard, CI (3 OSes + DCO), repo docs | `cb04e35` |
| 10 module builders (in parallel) | core, spine, resume, browser, mail, discovery, outreach, console, testbed, deploy; each on `build/<module>` | 10 merge commits |
| Integration | All branches merged with no conflicts. Contract change requests applied. Composition root `snoozehire.app` built. 16 end-to-end tests added. ADR build notes written | `e86ea6d`, `f74c4c2`, `0ba0eea` |
| Review round 1 (5 lenses) + fixes | privacy, browser gate, spine recovery, policy, mail/outreach/notify, engine wiring, console wiring, console, plugin/deploy | `e476c87` … `f57457c` |
| Review round 2 + fixes | QA1 answer tracing, BF1 in the workflow, gate hardening (disguised submits, dry run, frameless requests, redirects, OTP targets), tracks and formats, portal accounts, outreach resume, PV4, PV6, H5 run reports, worker kill switch | `e441fe5` … `d1946ab` |

The fix rounds took every high and medium finding. Low findings were not taken; they are listed in §7.2. Before this report, main had 79 commits, all by the repo-local no-reply identity. Every non-merge commit since the build started is signed off (DCO). The 5 design commits from before the build are not, but the CI DCO job checks pull requests only.

## 3. What was built

About 65,000 lines of Python in 288 source files under `engine/src/snoozehire/`, plus about 53,000 lines of tests (`engine/tests/`, `testbed/tests/`).

| Area | Packages | What it does |
|---|---|---|
| Contracts | `contracts/` | Pydantic models and Protocols for jobs, adapters, connectors, driver (with `FakeDriver`), resume, tools, policy, config and errors. Adapter contract version 1.0 (X5) |
| Core | `store/ vault/ policy/ config/`, `engine/alembic/` | SQLAlchemy 2 store, member-scoped repositories, 3 Alembic migrations with a backup before migrating. Envelope-encryption vault (keyring on laptops). Policy service: caps, per-source daily budgets, the shared LinkedIn action budget, T7 budgets, idempotency keys, kill switch, auto-pause, autonomy switches. Validated YAML config |
| Spine | `spine/ driver/ mcp/` | DBOS job workflow per opportunity: plan → BF1 posting check → ATS loop → apply → record. Crash recovery with an apply marker and key reconciliation. Per-member and server-wide queue limits, schedules, run windows. `ClaudeCodeDriver` (`claude -p`, clean config dir, engine tools only) and `MeteredDriver` (T7). MCP tool server over loopback HTTP with per-job tokens. Read-only stdio conductor server (`snoozehire mcp serve`) |
| Resume | `profile/ tailoring/ scoring/ render/` | Import (PDF, DOCX, LaTeX, Markdown) into a fact bank, by script and AI. Versioned profile, standing answers, Q&A bank, country packs, converters. JD extraction, tailoring, machine fabrication check, deterministic ATS scorer, separate evaluator. PDF and DOCX rendering with a parse check |
| Browser | `browser/ adapters/` | Gated session (submit gate, domain and tenant pinning, BF2 backstop, answer provenance, secret scrubbing), tier-2 `observe/act/extract`, evidence, BF1 check, wall detection, LinkedIn budget and warning detection. Tier-1 adapters: testbed, Greenhouse, Lever, Ashby, Workday, LinkedIn Easy Apply. X6 proposal writer |
| Mail | `mail/` | IMAP/SMTP connector: read-only `BODY.PEEK`, scoped and authenticated OTP fetch, deterministic Message-IDs, sent log. Job-mail monitor with rules plus a tool-less classifier. Fake IMAP/SMTP servers in `engine/tests/mail/fakes/` |
| Discovery | `discovery/ screening/` | LinkedIn search, JobSpy boards (incl. Naukri, no proxies), job-alert emails, public ATS board APIs. Cross-source dedup (X8), ghost and repost observations, prior-history import. Screening: role, level, years, stack match, work authorization, locations (LOC1–7), salary, blocklist, cooldown |
| Outreach | `collector/ outreach/ inbox/` | LinkedIn post collector, classifier, routing, scam flags. Contact finding and Reacher verification, genuineness check, drafting under the fact-bank rule with the tailored resume attached. Gated sending, follow-ups, reply handling, durable SQL store. LinkedIn inbox reader |
| Console | `console/ notify/` | FastAPI + Jinja2 console: setup wizard (resume + AI read, roles, cities, profile and standing answers, salary, Claude token, Gmail, LinkedIn, past applications), settings (caps, resume tracks, portal accounts), monitoring sheet with funnel and CSV/XLSX/JSON export, Needs attention, run controls, admin. Email, WhatsApp Cloud API and console notifiers; signed webhook; hourly Google Sheets sync |
| Engine wiring | `app/`, `doctor/` | `build_engine` composition root. `EngineRuntime` (tool server, DBOS spine, every module's schedule, maintenance timer for keep-awake, retention, digest and sheet sync). Worker routing for the team server. `snoozehire doctor` |
| Deploy | `server/`, `worker/`, `deploy/`, `plugin/`, `skills/`, `docs/user/`, `docs/security/` | Engine and worker Dockerfiles, compose templates, run supervisor. `snoozehire server install/update/rollback/member`, encrypted backups, keep-awake helpers. Claude Code plugin (10 commands, hooks, conductor skill). 16 skills in `skills/`, 7 of them portal playbooks (Ashby, Greenhouse, Lever, LinkedIn, testbed, unknown, Workday). User docs and threat model |
| Testbed | `testbed/` | "Acme Careers" FastAPI portal: multi-step form, upload, email OTP (code and link), review then submit. Traps: hidden-submit Next, closed posting, prompt injection, CAPTCHA, bot wall. Plus a LinkedIn-like site and 35 HTML snapshots |

## 4. Test and type-check results

**Tests per area** (collected; live tests in brackets, deselected by default):

| Area | Tests | Area | Tests |
|---|---|---|---|
| contracts | 132 | mail | 230 (+3 live) |
| cli | 7 | discovery | 325 (+3 live) |
| core | 158 (+1 live) | outreach | 241 (+3 live) |
| spine | 310 (+3 live) | console | 317 (+2 live) |
| resume | 235 (+2 live) | deploy | 309 (+4 live) |
| browser | 302 (+3 live) | e2e | 100 |
| testbed | 143 | repo-wide (privacy guard, network guard) | 6 |

Total: **2815 run, 24 live**.

**End-to-end tests** (`engine/tests/e2e/`, 100 tests). All use the testbed, the fake mail servers and `FakeDriver`, with no network beyond localhost. They cover these flows:
- **Apply:** a discovered job is screened, tailored and submitted exactly once. The flow includes the OTP from the fake mailbox, confirmation detection and saved evidence.
- **Traps:**
  - the hidden-submit Next, caught by the backstop with no duplicate;
  - injection pages, blocked by pinning;
  - CAPTCHA and the bot wall, both parked;
  - a closed posting, closed by BF1 before any browser;
  - invented tier-2 answers, refused (QA1);
  - dry runs and held runs, which never submit;
  - non-Latin company names.
- **Policy:** the kill switch before a run, during a run, on the worker and from another process; pauses; daily and company caps.
- **Durable spine:** applies once, then halts.
- **Modules:** discovery, collector, mail monitor and LinkedIn inbox runners; outreach end to end with follow-up and opt-out.
- **Notifications:** WhatsApp, webhook, digest and sheet wiring.
- **Setup and accounts:** portal accounts (Workday sign-in from the vault), the profile step and the BF13 filter, AI resume import.
- **Other:** worker routing, doctor, tier-2 skills.

**Evals (OS5, offline):**

| Eval | Requirement | Result | Note |
|---|---|---|---|
| Post classifier | QA2 | Precision ≥0.95, recall ≥0.9 on 40 labelled posts | With an accurate and an adversarial scripted model |
| Mail pre-classifier | QA3 | 101/101; offer, interview and assessment recall 1.0 | The set was written alongside the rules, so the score is optimistic |
| JD extractor | QA4 | 98.75% field-level on 10 JDs | Heuristic extractor; the real-model eval is a live test |
| Fabrication check and scorer | QA1, C3, BF18 | Unit and e2e tests | |

**Live tests (24, `pytest -m live`, skipped by default):** browser (3), console (2), core vault (1), deploy (4), discovery (3), mail (3), outreach (3), resume (2), spine (3). §8 says which environment variables each needs.

## 5. Requirement coverage matrix

**Status legend:**
- **done:** built, wired into the running engine (or the repo, docs or CI for project items), and covered by offline tests. "Live" in the notes means the item still needs a check in §8.
- **partial:** built, with the named gap.
- **live-only:** the code exists and is tested offline, but the requirement can only be met or proven with real accounts, hardware or the pilot.
- **missing:** not built.
- **n/a:** deferred by the requirements themselves.

### ON: Onboarding and profile
| ID | Status | Evidence / gap |
|---|---|---|
| ON1 | done | `/snoozehire:setup` and the console wizard. The resume is read by script, then by AI (`profile import --ai`, console "Read it with AI"), and the member confirms the AI facts before they are saved. AI facts waiting for confirmation are held in memory. Setup time is unmeasured (pilot) |
| ON2 | done | `profile/importer.py`, `readers.py`: PDF, DOCX, LaTeX, Markdown → fact bank with source references |
| ON3 | done | Console profile step and `snoozehire profile edit/show`. EEO answers default to "prefer not to say" |
| ON4 | done | Country packs IN, US, UK/EU. Work authorization per country, used as the BF13 hard filter (e2e `test_profile_wiring.py`) |
| ON5 | done | `resume.tracks` config with a console editor. `select_track` runs in the workflow; provenance records `track_id`. The `resume_tracks` table is unused |
| ON6 | partial | Gmail step and LinkedIn sign-in (noVNC on the server, headed browser on a laptop; live). The wizard offers no Naukri sign-in |
| ON7 | done | `snoozehire doctor`: store, schema, mail, Claude token, caps, browser/CDP, PDF and LaTeX toolchains, adapter contract versions and R4 status, tools |
| ON8 | done | Unanswered questions park as `needs_answer`. Resolving one saves the answer to the Q&A bank under the question (console, tier-2 parks) |
| ON9 | done | Profile and fact bank hold years per skill, links (GitHub, portfolio), level ladder, open-source facts |
| ON10 | done | `snoozehire discovery history --commit` and the console "Past applications" step. A8 screening reads the imported history |
| ON11 | done | Versioned profile, fact bank and Q&A bank. Provenance records the fact-bank version |

### A: LinkedIn Easy Apply
| ID | Status | Evidence / gap |
|---|---|---|
| A1 | done | `SearchConfig` and the LinkedIn search source. Synthetic fixtures; live |
| A2 | done | `discovery.pages.suggest_pages` from the caps; the user can override. Also implemented in the config loader, as advisory only |
| A3 | live-only | Job pages are parsed from fixtures. Lazy-loaded JD scrolling on real LinkedIn is unverified, and there is no dedicated JD reader |
| A4 | done | `screening/`: role family, level, years, stack match, location, work authorization, pay floor, blocklist, history, cooldown |
| A5 | done | `linkedin_easy_apply` adapter on a synthetic fixture. Real markup is live |
| A6 | done | Submitted only on a new confirmation (`ConfirmationTracker`, BF2) |
| A7 | partial | The tracker is re-checked right before Submit. The job page is re-checked by BF1 before tailoring, not right before Submit |
| A8 | partial | Screening applies the 90-day cooldown and the per-company cap; the gated submit charges the company cap. The cap is missing from the plan-step precheck and from the console's confirm-submitted path (§7.2) |

### B: Company careers portal
| ID | Status | Evidence / gap |
|---|---|---|
| B1 | done | Portal detection; Greenhouse, Lever, Ashby, Workday and testbed adapters, with tier 2 for iCIMS, SmartRecruiters, Taleo and unknown portals. LinkedIn's off-site Apply leads to the careers adapter (e2e `test_linkedin_external_apply.py`). Live: real markup, and a signed-in Apply button with no href |
| B2 | done | Tier-2 generic flow, then a proposed adapter or playbook as a diff (X6), never applied |
| B3 | done | Account creation (on by default since 30 November 2026, §7.0) through the policy layer; the password goes to the vault (keychain on laptops) and the account is persisted. When on, it creates an account at any credential prompt on a host with no stored account (§7.3) |
| B4 | done | OTP scope: expected senders (Public Suffix List), DMARC or aligned DKIM, time window, at most 2 reads, never shown to the model, typed only into OTP-shaped fields. Live: Gmail `Authentication-Results` |
| B5 | done | `fill_credential` from the vault. Portal accounts are added in console settings or with `snoozehire vault account`. Workday sign-in is covered end to end |
| B6 | partial | CAPTCHA, bot wall and blocked uploads park with their materials. There is no 2FA-push or device-approval detection (a model run can still park `two_factor`) |

### C: Tailor and screen loop
| ID | Status | Evidence / gap |
|---|---|---|
| C1 | done | `tailoring/jd.py`: LLM extractor plus a heuristic one (QA4) |
| C2 | done | `select_track` in the workflow |
| C3 | done | `MachineFabricationChecker`: every line cites fact IDs; invented skills, metrics, dates and titles are blocked |
| C4 | done | Deterministic scorer plus a separate evaluator run that gets no tailoring context |
| C5 | done | ATS loop with target 90 and at most 3 rounds; every round is logged |
| C6 | done | After 3 rounds the best version is submitted, whatever its score |
| C7 | done | Early stop on genuine gaps (`missing_in_master` vs `genuine_gaps`) |
| C8 | done | `render/parse_check.py`: text layer, reading order, contact info, headings |
| C9 | missing | `LlmCoverLetterWriter` and `cover_letter_checker` exist but are never called. Cover-letter fields stay unanswered and "why us" questions park |
| C10 | done | Provenance: the exact file and its hash, every round's score, the chosen round, the JD snapshot, the fact-bank version and the track. Linked to the opportunity by `record_preparation` |
| C11 | partial | PDF by default; DOCX via config or an adapter that declares DOCX only; the member's own .docx or .tex template. Gaps: no run-time detection of a DOCX-only upload, no console template upload. LaTeX compiling is live (toolchain) |

### D: Passive collector
| ID | Status | Evidence / gap |
|---|---|---|
| D1 | done | Scheduled, budgeted `PostCollector` scan. Real LinkedIn DOM is live |
| D2 | done | Rules plus a tool-less classifier (QA2) |
| D3 | done | Job link → apply, "email me" → outreach, "DM me" or comment → park |
| D4 | done | Durable post log (`collector_posts`, migration 0003) |
| D5 | done | Scam flags (pay to apply, ID requests, personal-domain HR, messenger-only). Flagged posts are never acted on |

### O: Outreach
| ID | Status | Evidence / gap |
|---|---|---|
| O1 | done | Published address, then pattern guess, then Reacher; catch-all counts as unverified. Live: Reacher with port 25 |
| O2 | partial | Domain-to-company match is enforced. The company is the post's own (headline), because `LinkedInProfileLookup` (poster's current company) is not wired |
| O3 | done | Fact-bank draft checked by C3 (`MachineFabricationChecker`); the tailored resume is attached (sha256 matches provenance, e2e) |
| O4 | done | Automatic send within caps, spacing and a cross-process lock; logged in `SqlOutreachStore` |
| O5 | done | One follow-up after 5 days, survives a restart (e2e) |
| O6 | done | Reply classification and a durable suppression list, also checked by the policy layer. Bounce and reply mail is not authenticated (§7.2) |
| O7 | done | Never the same person twice per campaign; at most 2 contacts per company |

### E: Monitor and tracker
| ID | Status | Evidence / gap |
|---|---|---|
| E1 | partial | One record per opportunity linking sources, provenance, contacts, emails and inbox events. The answers submitted are not persisted (`ApplicationRepository` is unused) |
| E2 | done | Full lifecycle including `unknown`, `submitted_unplanned` and ghosted after 21 days; park is a flag |
| E3 | done | `JobMailMonitor` on the mail-monitor schedule, matched to opportunities |
| E4 | done | `LinkedInInboxReader` on its schedule, deduplicated by thread, within the LinkedIn budget. Real DOM is live |
| E5 | done | Action items with links and deadlines (assessments, scheduling, "complete your application") |
| E6 | done | Dispatcher: console Needs attention, email (instant, plus a daily digest), WhatsApp Cloud API templates. Live: WhatsApp |
| E7 | done | Monitoring sheet with funnel; CSV, XLSX and JSON export; hourly one-way Google Sheets sync. Live: real Sheets |
| E8 | done | Track and notify only; no automatic replies |

### M: Mail connectors
| ID | Status | Evidence / gap |
|---|---|---|
| M1 | done | IMAP/SMTP with an app password. Live: real Gmail |
| M2 | n/a | Outlook deferred (Q7) |
| M3 | done | Optional separate sender mailbox (`sender_address`, `sender_app_password_secret`) |
| M4 | done | `EXAMINE` + `BODY.PEEK` (never sets `\Seen`), scoped OTP, sending only to verified contacts |

### X: Extension SDK
| ID | Status | Evidence / gap |
|---|---|---|
| X1 | done | `SourceAdapter` contract; 4 source kinds |
| X2 | done | `ApplyAdapter` detect → fill → submit → verify, with defined outcomes |
| X3 | done | `MailConnector`, `Notifier`, `SheetSync` contracts with implementations |
| X4 | done | Offline fixtures for every adapter and source. They are synthetic and must be re-captured (scrubbed) from real pages (live) |
| X5 | done | `CONTRACT_VERSION = "1.0"`; adapters declare it; doctor checks it |
| X6 | done | Proposals are written to `<data>/members/<id>/proposals/` and never applied |
| X7 | done | `docs/user/portal-status.md` and `server/status_matrix.py` from adapter health. Every portal is "untested" until the live runs |
| X8 | done | Identity key (company + normalized title + requisition ID); platform IDs are aligned through discovery's `align_to`. `IdentityKey.platform_ids` was deferred |

### LOC: Location targeting
| ID | Status | Evidence / gap |
|---|---|---|
| LOC1 | done | Location screening on every source, the collector and outreach |
| LOC2 | done | Alias table as data (`screening/data/locations.yaml`) |
| LOC3 | done | Any listed location matches |
| LOC4 | done | Remote switch (in country / anywhere / none) |
| LOC5 | done | Unknown location → `screened_skipped` with park info `location_unknown` (stored as skipped, not eligible-and-parked; ADR-0003 note) |
| LOC6 | done | Source location filters, results always re-checked |
| LOC7 | done | JD language detection; English by default |

### TM: Team and self-hosted deployment
| ID | Status | Evidence / gap |
|---|---|---|
| TM1 | live-only | `snoozehire server install/update/rollback`, compose, backups. Never run on a real server |
| TM2 | done | Every repository is member-scoped; `MemberScopeViolation` tests |
| TM3 | done | Token in the vault, never logged; a rejected token pauses with a HIGH alert; doctor checks it. Live: S2 |
| TM4 | live-only | noVNC sign-in into a per-member worker profile (S3). Per-member Gmail and portal accounts are done |
| TM5 | done | Console with Tailscale identity (server) or a localhost token (laptop), CSRF, rate-limited login. Live: S5 |
| TM6 | partial | Member and admin roles; the admin sees aggregate counts only. Duplicate Tailscale logins are not refused, and rebinding a login is not audited (§7.2) |
| TM7 | done | Per-member schedules in each member's time zone; one LinkedIn job per member, 3 server-wide. The "≤2 other portals per member" sizing note is not enforced |
| TM8 | done | Laptop mode (persistent Chromium, keychain, plugin). Live: S6 |
| TM9 | done | Per-member workers for browser and model runs; a CDP endpoint is claimed by one member; job-scoped tokens. Live with real workers |

### G: Configuration
| ID | Status | Evidence / gap |
|---|---|---|
| G1 | done | `SnoozeHireConfig`: searches, pages, cities, caps, ATS 90 / 3 rounds, schedules, autonomy, resume tracks |
| G2 | done | Strict validation (unknown keys, YAML 1.2 scalars, duplicate keys); changes apply on the next run |

### H: Run control
| ID | Status | Evidence / gap |
|---|---|---|
| H1 | done | Schedules for apply, discovery, collector, mail monitor, LinkedIn inbox and follow-ups, all with runners |
| H2 | done | Idempotency keys with unique constraints, member locks, the outreach send lock |
| H3 | done | DBOS recovery (kill -9 test), apply marker, key reconciliation after a crash |
| H4 | done | `dry_run` everywhere except submit and send. A dry run sends no form step, so it checks only step 1 of a multi-page form |
| H5 | done | `run_logs` rows: applied, skipped and parked by reason, errors, tokens, estimate; shown in `policy status` and the console. Collector and mail classifier tokens are not counted |
| H6 | partial | Switches for submit, OTP, account creation and outreach send; fully automatic by default. With submit off there is no per-job approval path (§7.2) |
| H7 | done | Kill switch stops in-flight runs (tokens revoked, processes and worker runs cancelled, workflows cancelled). Auto-pause on LinkedIn warning, bounce rate, T4 budget stop (until local midnight) and R4 failures, each with a notification. A global kill switch notifies nobody |
| H8 | done | Plugin commands: setup, status, run, pause, resume, parked, stop, export, delete, doctor. "Run now" and "resolve a parked item" open the console |
| H9 | done | A resolved park resumes without redoing finished steps |
| H10 | done | Run window and keep-awake from the maintenance timer (laptop). Live: real OS helpers |

### Safety (S)
| ID | Status | Evidence / gap |
|---|---|---|
| S1 | done | Per-member caps, the shared LinkedIn action budget, per-source daily budgets, pacing. Unvalidated against LinkedIn's real limits (live). BF26 is missing |
| S2 | done | C3 machine check; tier-2 answers must trace to `lookup_answer` or contact values (`UNTRACED_ANSWER`) |
| S3 | done | Tool-less reading steps, job-scoped tools, pinning, allowlisted send, model `park_job` reasons allowlisted |
| S4 | done | Hard stops on payment fields, ID uploads and sensitive fields. Live: 3 real unknown portals |
| S5 | done | Scoped `allowed-tools`, defence-in-depth hooks, no permission bypass. Live: S6 |
| S6 | done | 25 emails a day, spacing, opt-out, bounce pause above 5% |
| S7 | done | Warning, restriction and sign-in pages are detected and pause the modules. The pause covers every module, MONITOR included, which is broader than the ADR-0006 note. Real page signatures are live |

### SEC: Security
| ID | Status | Evidence / gap |
|---|---|---|
| SEC1 | done | Keychain on laptops (encrypted-store fallback), envelope encryption on the server; secrets scrubbed from model output, logs and traces. Live: real keychain test |
| SEC2 | done | `docs/security/threat-model.md` |
| SEC3 | done | `SECURITY.md`, `uv.lock`, Dependabot, adapters reach secrets only through the gate |
| SEC4 | partial | HTTPS and login with 2FA through Tailscale, rate-limited login, audit log, encrypted backups. Automatic security updates are only documented. The webhook body limit can be bypassed with a chunked body (§7.2). Live: S5 |

### PV: Privacy
| ID | Status | Evidence / gap |
|---|---|---|
| PV1 | done | No project backend; `telemetry: false` by default |
| PV2 | done | `docs/user/safety.md` |
| PV3 | done | Third-party data pruned after 180 days (configurable); export, delete; GDPR/DPDP note. LinkedIn inbox thread states are not in the prune |
| PV4 | done | `snoozehire store export` (zip) and `store delete` (rows, files, evidence, browser profile, keychain secrets, DBOS history) |
| PV5 | done | `docs/user/safety.md` |
| PV6 | partial | Saved pages are gzipped, and step traces expire after 30 days in the daily maintenance. Screenshots are full-page PNG, not compressed |

### R: Reliability
| ID | Status | Evidence / gap |
|---|---|---|
| R1 | done | Idempotency keys, the gate, the BF2 backstop with `record_performed`, crash reconciliation; exactly-once e2e tests incl. hidden submit and concurrency |
| R2 | partial | Adapters park `selector_broken` and never guess-click. There is no changed-DOM fixture test for the Greenhouse or Lever adapters |
| R3 | done | Known lifecycle state after a crash (marker, `unknown` + re-check park) |
| R4 | done | `AutoPause` marks an adapter degraded after repeated failures and pauses apply; the status matrix reflects it |

### T: Performance and cost
| ID | Status | Evidence / gap |
|---|---|---|
| T1 | done | Caps (10–25 a day) in config; real throughput is measured in the pilot |
| T2 | live-only | Schedules and recency filters exist; freshness is measured in the pilot |
| T3 | live-only | Daily collector schedule; latency is measured in the pilot |
| T4 | done | Per-run token budget stop (lifts at local midnight); run reports with actual and estimated tokens |
| T5 | done | Model tiers (cheap / standard / strong). Fit on Pro vs Max is measured in the pilot |
| T6 | partial | A 30-minute cap per tier-2 step only; no end-to-end deadline per job; the median is unmeasured |
| T7 | done | Turn and token budgets per application, kept across attempts. The ≤40k baseline is live (S2) |

### IN: Portability
| ID | Status | Evidence / gap |
|---|---|---|
| IN1 | live-only | Plugin marketplace and `uv tool install snoozehire`; the PyPI name is not registered (S6) |
| IN2 | partial | CI configured for macOS, Windows and Ubuntu; only macOS has run. Windows ACLs on the key file are not checked |
| IN3 | done | Claude Code CLI plugin; the automation browser is Playwright Chromium (ADR-0005). Desktop app is live (S6) |
| IN4 | done | Alembic migrations 0001–0004, a backup before migrating, migration tests |
| IN5 | done | LaTeX is optional |

### OS: Project health
| ID | Status | Evidence / gap |
|---|---|---|
| OS1 | done | Apache-2.0, DCO job in CI |
| OS2 | done | `CONTRIBUTING.md`, code of conduct, issue templates (portal broke, new portal, new source) |
| OS3 | partial | CI runs every adapter's fixture tests on 3 OSes. No `CHANGELOG.md` and no release workflow |
| OS4 | done | `docs/user/`: quickstart, configuration, adapter guide, portal status, safety, server |
| OS5 | done | QA1–QA4 evals run in pytest on labelled fixtures. Real-model evals are live |

### QA: Quality of AI decisions
| ID | Status | Evidence / gap |
|---|---|---|
| QA1 | done | C3 on every resume and outreach email; tier-2 typed answers traced. Residuals: traced by value, not by question; tier-1 answers come from the provider untraced; cover letters are unreachable |
| QA2 | done | Offline eval passes (40 posts). There is no real-model live test yet (§7.1) |
| QA3 | partial | 101/101 offline, but on a set written alongside the rules. The real-model live eval is broken (§7.1), and the set needs real-world samples |
| QA4 | done | 98.75% offline on 10 JDs. Real model is live |

### L: Legal
| ID | Status | Evidence / gap |
|---|---|---|
| L1 | done | README and first-run disclaimer (`server/disclaimer.py`) |
| L2 | done | Name "SnoozeHire", no third-party marks |
| L3 | done | No copied code; `NOTICE` credits the Resume-Matcher weighting idea; the privacy review's n-gram check found only generic phrasing ported from the prototype |

### K: Constraints
| ID | Status | Evidence / gap |
|---|---|---|
| K1 | done | Plugin plus `claude -p` runs |
| K2 | done | Only the member's own accounts and signed-in browser |
| K3 | done | App password needs 2-step verification (documented) |
| K4 | done | Keep-awake during the run window |
| K5 | done | Blocked uploads park as `upload_blocked` |
| K6 | done | All commits use the personal no-reply identity |

### BF: Features borrowed from other projects
| ID | Status | Evidence / gap |
|---|---|---|
| BF1 | done | `HttpPostingChecker` step before tailoring (e2e on testbed job qa-7). Live: Cloudflare-fronted pages may park as `bot_wall` |
| BF2 | done | Change-based `ConfirmationTracker`; unconfirmed → `unknown` |
| BF3 | done | Screenshot, gzipped page and masked trace per application; dry runs keep evidence |
| BF4 | done | Portal account table (`portal_accounts` + vault); at most 2 OTP reads per form (gated in browser and connector) |
| BF5 | done | Bot wall parks as blocked; no retry |
| BF6 | done | Stuck detection, one escalation to the strong model, then park |
| BF7 | done | Hard stops on sensitive required fields |
| BF8 | done | Locked facts plus banned words, with retries |
| BF9 | done | Expired / retriable / permanent; backoff 1 h doubling to 24 h; park after 4 failures |
| BF10 | done | Q&A bank with stats, JSON/CSV import and export, overwrite flag |
| BF11 | done | Parks rather than guesses |
| BF12 | done | Lakhs, monthly, notice and currency converters |
| BF13 | done | Sponsorship → authorized → citizenship, per country, also as a hard filter |
| BF14 | done | Bad words, clearance, title excludes, blocklist |
| BF15 | done | Weighted stack match with a minimum |
| BF16 | done | JobSpy incl. Naukri, no proxies, blocked vs zero results. Live: real boards |
| BF17 | done | Salary parsing and annualizing |
| BF18 | done | Deterministic scorer listing missing keywords the master resume has |
| BF19 | done | PDF parse check |
| BF20 | done | Ghost and repost observations, never verdicts |
| BF21 | done | Job-alert email source. Live: real alert layout |
| BF22 | done | Greenhouse, Lever, Ashby board APIs. Live: real APIs |
| BF23 | done | Follow-ups; replies written back (`record_signal`, lifecycle) |
| BF24 | done | Reacher client (reachable / risky / invalid / unknown, catch-all, MX). Live: port 25 |
| BF25 | done | Needs attention queue, skip reasons in run reports |
| BF26 | missing | No Easy Apply slot rationing beyond `applications_per_day` |
| BF27 | n/a | Nice-to-have; no external MCP servers adopted |

The product principles (PR-1 to PR-6) and personas (U1 to U5) have no rows of their own; the IDs above cover them.

**Partial (16):** ON6, A7, A8, B6, C11, O2, E1, TM6, H6, SEC4, PV6, R2, T6, IN2, OS3, QA3. **Live-only (6):** A3, TM1, TM4, T2, T3, IN1. **Missing (2):** C9, BF26. **n/a (2):** M2, BF27.

## 6. Deviations from the architecture

The decisions stand. Deviations are recorded in each ADR's "Build notes" section and summarised in `docs/architecture.md` §10. The ones that matter most:
- **No separate laptop plugin driver.** Laptop job runs use the same `ClaudeCodeDriver` with a stored `setup-token`. The plugin is a thin conductor with a read-only stdio MCP server (ADR-0001, 0003, 0011).
- **One DBOS queue.** The spine enforces one active workflow per opportunity itself; the "≤2 other portals per member" sizing note is not enforced (ADR-0001).
- **The WhatsApp webhook is a separate app on port 8767,** and Funnel points only there (ADR-0008).
- **The submit gate is stricter than ADR-0005 in most places.** It is relaxed in one: a `type=submit` control whose whole name is a plain step ("Next", "Continue", "Verify code") may be pressed outside a review step. Dry runs send no step (ADR-0005).
- **Resume data lives in versioned files, not SQL tables,** and resume tracks live in config (ADR-0009).

This report's commit also corrects stale build notes in ADR-0001, 0009 and 0011 that still listed gaps the review rounds had closed.

## 7. Known gaps

### 7.0 Fixed after this report
- **Production switch for real sites** (was §7.1 item 1).
  - `EngineSettings.from_env` reads `SNOOZEHIRE_BROWSER_LIVE` (`browser.settings.live_from_env`). It is off unless set to `1`/`true`/`yes`/`on`, and any other value is refused at start.
  - `snoozehire console serve --live/--no-live` sets it and prints which mode is on.
  - The server's generated `compose.yaml` sets it to `1`.
  - Tests: `engine/tests/browser/test_live_switch.py`, `engine/tests/console/test_cli.py`, `engine/tests/deploy/test_compose.py`.
- **The QA3 live eval** (was §7.1 item 6) now uses `live_driver_for_tests(tmp_path)` and skips without `SNOOZEHIRE_LIVE_CLAUDE_TOKEN`.
- **Laptop: nothing told the user to start the engine.**
  - The engine runs inside `snoozehire console serve`, but `/snoozehire:setup` and the quickstart only ran `console open`, which opened a dead page.
  - `console open` now checks the port and says how to start the console.
  - The setup command and the quickstart ("Start the engine") now cover starting it, along with the first-run order: `dry_run`, then one real application, then higher caps.
- **Owner's decision: portal sign-in and account creation are on by default** (B3, B5, H6; requirements change log, 30 November 2026). Each can still be turned off, and `caps.account_creations_per_day` (default 3) still applies. Because of the B3 residual in §7.3, members should save the portal accounts they already have before the first live run, so the engine signs in with those and doesn't try to create new ones.
- **A fresh laptop install could not start.**
  - `console serve` crashed at startup with `no such table: kill_switches`. Nothing in the laptop setup ran `snoozehire store migrate`, and every console test migrated first, which hid the problem.
  - The laptop console now migrates on startup (backup first when there is data). A server still migrates through `server install`/`update`.
  - Checked by starting the real `console serve` on an empty data directory: `/login` returns 200, a second start works, `doctor` reports schema 0003, and no keychain items are created.
  - Regression test: `engine/tests/e2e/test_console_fresh_start.py`. It fails without the fix.
- **No console form could be submitted from a real browser.**
  - Every POST, starting with the resume upload, answered 403 "cross-site request refused".
  - Cause: under `Referrer-Policy: no-referrer`, Chromium sends `Origin: null` on form posts, and the CSRF origin check rightly refuses `null`. The console tests post through an HTTP client that sends no `Origin`, so they never saw it.
  - Fix: the header and the `<meta name="referrer">` are now `same-origin`. Other sites still get no referrer, and the console's own posts carry their real origin.
  - Regression test: `engine/tests/console/test_browser_forms.py` uploads a resume from headless Chromium. It fails without the fix.
- **The mail monitor re-alerted its own alerts** (seen on the owner's first live night).
  - Alerts and the digest go to the member's own inbox. Their subjects ("[SnoozeHire] Assessment: …") matched the monitor's job keywords, so every tick alerted the previous tick's alerts again, each time with one more "[SnoozeHire]" in the subject.
  - Fix: a first rule makes any mail with `[SnoozeHire]` in its subject decisive noise (`contracts.connectors.is_own_notice`). It is never stored, classified by a model or alerted.
  - Shop promotions ("Save up to ₹8,000 with your offer from Google Play") matched the offer rule ("your offer from"). Promotion phrases in the subject are now noise, checked before the decision rules; real offer subjects still classify as offers.
  - Alerts and the digest are now HTML emails with the plain text as their alternative. An alert shows the sender, the time received in the member's zone, any deadline and a readable start of the mail. Snippets drop the `<[link]>` placeholders (`mail.otp.readable_snippet`), and every value is HTML-escaped.
  - Tests: `engine/tests/mail/test_rules.py`, `engine/tests/mail/test_units.py`, `engine/tests/console/test_email_notifier.py`.
- **Every setup page took about 8 seconds, and the LinkedIn step could never show as done.**
  - The checklist ran the full health probe on every page: a live IMAP/SMTP login and a Claude token call. It used only one result from it, `linkedin`, and the real probe never produced that one.
  - Fix: `HealthProbe.check(member_id, live=False)` runs only the local checks. Setup uses it, and pages now load in about 10 ms. The probe now reports `linkedin` from the member's persistent browser profile: an unexpired `li_at` cookie in Chromium's cookie database, read-only, names and expiry only (`browser/cookies.py`). The admin page and `doctor` still run the live checks; `doctor` shows LinkedIn as a warning until the member signs in.
  - Tests: `engine/tests/browser/test_cookies.py`, `engine/tests/e2e/test_console_health.py`, `engine/tests/console/test_setup.py`.
- **First live runs (1 December 2026).** The owner's first real runs found these. Each one is fixed and has a test:
  - **The laptop had no LinkedIn sign-in window.** The console's "Open the sign-in browser" was never wired. `app/sign_in.py` opens a visible window of the member's own SnoozeHire profile at LinkedIn's sign-in page; it is window-sized, with no fixed 1280x720 page, so the sign-in check's buttons are not cut off.
  - **The resume step showed as not done after a restart.** The import summary was only held in memory. `EngineResumeImporter.latest` now rebuilds it from the stored fact bank.
  - **LinkedIn's late-2026 layout read 0 jobs.** `/jobs/search-results` has obfuscated classes and `componentkey="job-card-component-ref-<id>"` cards; job pages have no `h1`, a "Company, X." link and an "About the job" section that loads after a scroll.
    - `discovery/sources/linkedin_search.py` reads both layouts.
    - The browser fetcher waits for the cards and scrolls job pages until "About the job" shows.
    - The new search ignores the city in the URL, so one page per city read the same 25 jobs four times. A page that repeats only known jobs now sends the rest of the page budget to the next pages.
  - **Real JDs ran past the AI step limits.** One JD extraction used 2,084 output tokens against a 2,000 limit. The step limits are now sized for real postings; the member's per-application budget still caps them.
  - **A real resume's "∼" broke the PDF.** The renderer spells out ∼, ₹, ★, ● and similar characters, and still refuses unknown ones instead of dropping them.
  - **Background browser.** `console serve --headless` (`SNOOZEHIRE_BROWSER_HEADLESS=1`) runs the engine's browser with no window, in Chromium's new headless mode with the full browser. It was checked live: LinkedIn reads work with the saved session. The sign-in window stays visible.
  - **Employer sign-in subdomains.** One employer's Apply moves from `www.example.jobs` to `passport.example.jobs`.
    - The pin and the run's `allowed_hosts` now include the employer's own registrable domain, using the same rule as OTP scoping.
    - They never include a multi-tenant ATS domain or a platform that hosts anyone's pages.
    - The apply instructions say that each allowed host covers its subdomains, and that credentials and codes go only through `fill_credential` and `fill_otp`.
  - **Still open from these runs:**
    - ~~That employer's sign-in then moves to another domain, `example.dev`; this needs an approve-once flow.~~ Fixed; see "Approve once" below.
    - ~~Accounts are saved before the site confirms them.~~ Fixed; see "Engine-made accounts wait for the site" below.
    - ~~On a Phenom portal, Next stays inert after step 1.~~ Diagnosed and fixed; see "Forms that stall on routine questions" below.
    - ~~A LinkedIn job without Easy Apply parks instead of following "Apply on company website".~~ Fixed; see the next entry.
- **"Apply on company website" behind a button (LinkedIn, late 2026).** The top card's Apply can be a plain button with no link. Clicking it opens a "Job search safety reminder" dialog. The company's URL appears only in the page's embedded data, next to the job's ID (`"offsiteApplyUrl"`).
  - **Discovery** reads that URL for the job's own ID, never a similar job's. Enrichment stores the external route.
  - **Jobs already stored with the LinkedIn route:** the Easy Apply adapter finds no Easy Apply but the company URL, and raises `AppliesOffsite`. The executor runs the job again on that site in the same attempt (`offsite_job`):
    - pinned to that site's hosts;
    - with that site's T7 turn budget (`MeteredDriver.set_known_portal` reads the policy headroom again);
    - storing the new route on the opportunity (`ApplyOutcome.moved_to`, `OpportunityStore.set_apply_route`).
  - **No loops:** a link back onto LinkedIn is refused, and the move happens at most once.
  - Tests: `test_company_website_apply_behind_a_button_comes_from_the_embedded_data`, `test_a_linkedin_job_without_easy_apply_moves_to_the_company_site`, `test_a_moved_apply_route_is_stored`.
  - **The move is stored even when the company site fails to load.** The retry then goes there directly.
- **Approve once: an employer's other sign-in domain (`spine/approvals.py`).** Some employers sign in on another domain of their own: one employer's Apply goes from `example.jobs` to an identity service on `example.dev`.
  - **Parking:** the gated session records each host it refused (`refused_hosts`, the browser's own record). A tier-2 run that ends without a submit parks as `site_not_allowed`, with that host in `ParkInfo.host`.
    - The host is never taken from the model's words. A CAPTCHA or other wall the engine saw, and a question for the member, still come first.
    - LinkedIn, IP addresses and loopback hosts are never offered.
  - **Approving:** Needs attention offers "Allow `<domain>` for `<employer site>` and continue". The domain is the refused host's registrable domain when one owner holds it, else the exact host.
    - The approval holds for that employer only, is versioned per member, and is listed on the Settings page with Remove.
  - **Pins:** the workflow adds the approved domains to `allowed_hosts`. The browser pin and the hosts the run is told stay the same list.
  - **Accounts:** once an employer has an approved domain, every sign-in step uses one portal account kept under the employer's site (`ApplyJob.approved_hosts`). The email on `passport.example.jobs` and the password on `example.dev` are one account, created and confirmed once.
  - **Not yet exercised live.** That job's per-application turn budget ran out before the flow reached `example.dev`.
  - **Automatic allow (opt-in `autonomy.allow_employer_domains`, at the owner's request).** A `site_not_allowed` park whose host is the employer's own other domain is allowed without asking (`approvals.auto_allowable`), the member is notified, and the run continues once in the same attempt. All of these must hold:
    - both domains are whole domains of one owner, not ATS tenants or shared sign-in services;
    - they carry the same name;
    - the name has at least 4 letters and is not a generic word.
  - Tests: `engine/tests/spine/test_approvals.py`, `engine/tests/console/test_site_approvals.py`, `test_a_sign_in_on_an_allowed_site_uses_the_employers_account`.
- **Engine-made accounts wait for the site (B3).** An account the engine makes up is still stored at once, with its password in the vault, so a site that did create it is never locked out by a new password. It is stored as **not confirmed** (`PortalAccount.confirmed`, migration `0004`).
  - **Confirmation** happens only on an engine-observed sign:
    - a code or link the site mailed to the member was entered (`fill_otp`);
    - or an application through it was confirmed.
  - **Until then,** `fill_credential` tells the run that the account is new and that it should use the create-account form, signing in only if the site says it exists. A confirmed account is reported as existing. This also tells the run sign-up from sign-in.
  - The Settings page marks unconfirmed accounts. Accounts stored before the migration count as confirmed.
  - **Made again after a removal (seen live).** An account the member removed left its creation key used up, so the engine could never create it again. A lookup that finds nothing stored now takes the host's next key (`host#2`, ...). A creation in flight keeps its key reserved, so two live accounts never come of it.
  - **One account per employer from the first run.** A sign-in on the employer's own sign-in subdomain (`passport.example.jobs` for a job on `www.example.jobs`) uses the account kept under the employer's domain, even before any approve-once. A sign-in on the apply host itself, or on a job platform's tenant, keeps its own host.
  - Tests: `test_an_engine_made_account_waits_for_the_site_to_confirm_it`, `test_a_new_account_is_created_first_and_confirmed_by_the_sites_code`, and the e2e `test_account_creation_is_stored_and_reused`.
- **Forms that stall on routine questions (Phenom, 1 December 2026).** A capture of the live page explains the stall. With "Next" pressed on an empty step 1, the page lists nine required fields. Four of them are routine questions with no saved answer:
  - "How did you hear about us?"
  - "Device Type"
  - "Country Phone Code"
  - "Country"

  The run may only enter values traced to the member's data (QA1), so it could not fill these, and Next stayed on step 1. The run was not a dry run (checked in the stored plan).
  - **Derived answers (`profile/derived.py`).** These are used only when nothing saved answers the question, and only when exactly one option matches:
    - country and phone country code, from the contact country;
    - "Mobile" for a number that is a mobile number by the country's numbering plan (India: 10 digits starting 6-9);
    - "How did you hear about us?", from where the engine first found the job (`lookup_answer`, `GetJobOutput.found_on`, `AnswerSource.JOB`).
  - **Blockers.** A click on Next or Continue that leaves the form on the same step returns `ActOutput.blockers`: the labels the page marks missing or invalid, with its messages. These are read without side effects and never include values. On the captured page it lists all nine fields.
  - **Custom dropdowns.** `select` now drives ARIA comboboxes and buttons that open a listbox in one step. It opens the list, types the filter when the field takes text, clicks the one option naming the value, and checks the dropdown shows it. Every click goes through the gate's own click, and the option must be traced. With several matches it refuses (no closest guess).
    - Only an element marked as a dropdown (`role` combobox or listbox, or `aria-haspopup=listbox`) qualifies. Opening it may send nothing, so a `select` can never press Next or Continue, even in a dry run.
  - **Fewer turns.** The apply instructions now:
    - batch independent fields into one message;
    - look up routine questions too;
    - use `blockers`;
    - park at once when a needed navigation is refused.
  - **Runs stop at engine parks.** Once the engine parked a run (a wall, a CAPTCHA, a stuck page), every further tool call is refused at once, so the run stops instead of spending its turn budget.
  - **Evidence of every unfinished run (BF3).** Each tier-1 and tier-2 run that ends without a confirmed submit keeps the masked step trace, a screenshot and the page. Before, these were kept only around a submit, so the Phenom stall could not be read back.
    - These diagnostics (a partly filled form) expire with the step traces (`evidence.trace_retention_days`, 30 days). Proof of an application stays.
  - **Shared sign-in services are never widened.** Okta, Auth0, Azure B2C, Microsoft Entra, OneLogin, Cognito and Salesforce, ServiceNow and SharePoint sites stay at the exact host for the pin, approve-once and OTP senders (`SHARED_HOST_DOMAINS`).
  - **Known limit:** the blocker report and the option search read the main page only. A form inside an iframe (some iCIMS and Workday tenants) gets neither.
  - **Not measured yet:** the turns saved by batching fields.
  - Tests: `engine/tests/resume/test_derived_answers.py`, `test_lookup_answer_says_where_the_engine_found_the_job`, `test_a_step_that_does_not_move_on_says_what_blocks_it`, `test_select_drives_custom_dropdowns_in_one_step`, `test_select_never_picks_among_several_matches`, `test_after_an_engine_park_every_further_step_is_refused_at_once`.
- **Walls, budgets and questions (1 December 2026, evening, the owner's plan).**
  - **A wall gets one visible retry.** A bot wall or CAPTCHA the engine met in the background browser is tried once more in the standard, visible window before the job parks (`VisibleRetry.prefer_visible`, `_engine_wall`). Only engine-observed walls qualify, never a model's word. Seen live: an employer's sign-in answered the background browser with 403.
  - **Handoff in the visible window (`browser.handoff_wait_seconds`, default 180).** When a CAPTCHA, a bot check or a sign-in wall appears in a visible window:
    - the member gets a high-priority alert ("Solve the check on <site> in the SnoozeHire window");
    - the gated session waits, polling every 3 seconds; the kill switch or a pause still ends the wait;
    - if the member clears it, the run continues; otherwise the job parks as before.

    The engine never solves anything. LinkedIn is never handed off (S7). Browser tool calls may run up to 10 minutes (`MCP_TOOL_TIMEOUT`).
  - **"Try again with a fresh AI budget."** A job parked because its AI budget ran out (`budget_exceeded`, or `stuck` with no budget left) gets that button in Needs attention. It calls `PolicyService.reset_application_budget`: the job's T7 counters start from zero, the usage history stays, and the reset is audited.
  - **Ask once (ON8).** Needs attention lists each question that parked jobs wait on, once, with the jobs that need it. One answer is saved to the Q&A bank and continues all of them (`POST /attention/answer`).
  - Tests: `test_an_engine_wall_is_tried_once_more_in_the_visible_browser`, `engine/tests/browser/test_handoff.py`, `test_a_fresh_budget_starts_a_jobs_t7_counters_again`, `engine/tests/console/test_fresh_budget.py`, `engine/tests/console/test_answer_once.py`.
- **Review of the day's work (`/code-review high 08f1c9a..HEAD`, 10 findings, all handled).**
  - **Visible fallback:**
    - its session runs with the visible window's settings, so a check there is handed to the member instead of parked at once;
    - a retry that is redirected off the pins still parks with the "apply link leads to" message;
    - a session is released and closed only when it is open;
    - a session is counted as open inside the lock, and a second tab counts as busy, so the mode never switches under a LinkedIn read;
    - with no display, the background browser comes back and that member is not switched again;
    - LinkedIn is never retried in a window (S7).
  - **Accounts:**
    - an account kept for the page's own host is found before the employer-wide key, so no second account is made;
    - an e-mail or user-name field alone never makes an account (seen live on a guest form). Only a password field does; the e-mail is typed from the sign-up address.
  - **Automatic allow:** an approval the store refuses means "ask the member"; an alert or audit that fails is logged and the apply step goes on.
  - **Closed notices:** only job-specific phrases count (not "this link is no longer active"), and they never replace a park waiting on the member.
  - **Refused sites:** a refused site replaces only a "could not go on" park (sign-in, unsure, stuck), never a question or a sensitive field. Social sign-ins (Google, Apple, Facebook, X, GitHub) are never offered.
  - **Not changed:** a job moved off LinkedIn ignores approvals for its first run on the new site; the next run, or the automatic allow, uses them.
- **Sites that drop the background browser.** A careers site answered the headless browser with `ERR_HTTP2_PROTOCOL_ERROR` but served a plain client normally.
  - With `--headless`, that error now parks the job as `bot_wall` ("refused the background (headless) browser"). Before, it was retried four times into the same refusal.
  - The browser is never disguised to get past such a check (non-goal, BF5). The member applies by hand or runs that job headed.
  - **Visible fallback (later the same day, at the owner's request).** With `headed_fallback` (default on), the session factory opens such a job again in the standard, visible browser (`HeadlessRefused`).
    - The site is remembered for later jobs.
    - The browser goes back to the background when idle.
    - The profile allows one browser, so the mode only changes while no session or tab is open. When the browser is busy, the job parks as before.
    - **Checked live.** The refusing site's job opened in the visible window. Its page then said "This job is no longer accepting applications": the job had closed after discovery, and the end-of-run screenshot showed it.
    - **Closed notices on rendered pages.** The site drew that notice with JavaScript, so the posting check's plain fetch never saw it. An AI run that ends without a submit now reads the closed-job phrases on the page itself (`browser.posting.closed_notice`) and ends `closed`, not parked. No site lesson is written for it.
  - Checked: the same page loads (HTTP 200) in a headed Chromium.
- **Self-learning site lessons (`spine/lessons.py`).** After every tier-2 run, a tool-less review step keeps at most 8 one-line lessons per site. A site is the employer's domain, the ATS family, or `linkedin`. The next run on that site gets them.
  - **Lessons are hints, never rules.** They reach the run as untrusted data. Code removes links, email addresses and code-like tokens and drops override-like text. Every change is a new version, and `FileLessonStore.rollback` restores the previous one. Instructions, tools, pinned hosts, honesty and the submit gate stay in code, out of the loop's reach.
  - **Reviews after a stuck run.** A stuck run has usually spent its turn budget. `MeteredDriver.run_review` still allows one review step: tool-less, at most 2 turns and 2,000 output tokens. Its usage is recorded. A review failure never changes the outcome.
  - **No review of a run that never acted.** When the trace holds only the opening page load, no review runs. Seen live: such a run wrote a "lesson" about its budget, which would have told the next run to look at the page less.
  - **Proposals unchanged.** The X6 adapter and playbook proposals stay review-only.
  - Tests: `engine/tests/spine/test_lessons.py`.
- **The sdist could not build a wheel.** The wheel's static force-include of `../skills` does not exist inside an unpacked sdist, so `uv build` and any source install failed. `engine/hatch_build.py` now takes `skills/` from the sdist root or from `../skills`, and the sdist carries `skills/`. Checked: `uv build` produces a wheel from the sdist with the same 17 skill files and 6 Alembic files as a direct wheel build.
- **Fewer jobs wait on the member.**
  - **Hiring-platform tenants are allowed without asking.** Seen live: one employer's apply flow went to a SuccessFactors tenant (`career2.sapsf.com`), and another's Apply link pointed to a Taleo tenant (`acme.taleo.net`). `on_job_platform` (SuccessFactors, Taleo, Workday, iCIMS, Greenhouse, Lever, Oracle Cloud and about 30 others, subdomains only, never `www`) feeds two rules:
    - `approvable_domain` keeps such a host exact, where it used to widen to e.g. `sapsf.com`;
    - `auto_allowable` allows it under `allow_employer_domains`, and the workflow reruns the job at once.
  - **A refused link is a reason too.** That click was refused before any navigation, so the park said "low confidence" with nothing to allow. `GatedSession` now also records refused links, but only to a hiring-platform tenant or to a domain carrying the employer's name, never a policy or social page. `refused_hosts` lists them, so the park names the site and approve-once can allow it.
  - **Questions answerable by now (`spine/revive.py`).** Before each apply run (scheduled and Run now), every `needs_answer` job whose question the member's answers now give is unparked: the same provider the form filling uses, once per job, question and day, kept in memory. `JobServices.answers` carries the provider.
  - **Try again** in Needs attention reruns a `needs_answer` job without saving an answer.
  - **Three questions the profile already answers** (seen live on the resumed jobs):
    - "Country/Region of Residence": the "region of" guard blocked it.
    - Years with a skill family ("Databases", "cloud platforms", "containers", "messaging"): the answer is the most years the fact bank records for any skill of that family, and nothing when none has years.
    - "Country of citizenship" or "Nationality" asks for a country; it used to get "Yes" from the yes/no rules. The answer is now the single country the profile marks as citizenship, and nothing when there is not exactly one.
  - Tests: `engine/tests/spine/test_approvals.py`, `engine/tests/spine/test_revive.py`, `engine/tests/console/test_try_again.py`, and one in `engine/tests/browser/test_session_round2.py`.
- **A 60-option cap on questions made a LinkedIn country-code select unanswerable.** Seen live: the required "Phone country code" select on LinkedIn Easy Apply lists about 250 countries, and "India (+91)" comes around the 100th. `FormField.question()` cut options at 60, so the answer provider never saw it, and the job parked as `needs_answer`. Questions now keep up to 500 options. Checked on the saved page with the member's profile: the provider answers "India (+91)".
- **The live view (`/live`): the engine at work as an isometric 3D city.**
  - **The page:**
    - each current job is a shop with the company's name on a sign and a state badge;
    - a character walks from a plaza to the job being worked on;
    - a speech bubble, a quest log and a running log show each step;
    - a HUD shows counters for applied, needs-you and queued;
    - **Play demo** uses fictional companies.
  - **Feed (`snoozehire/live.py`).** `LiveBoard` keeps the newest 400 events per member, in memory only, and its publishing never raises. Each event holds only fixed names: a workflow step, a browser action, an outcome, the page's host and an ATS round's score. It never holds a typed value, field label, page text or model output.
  - **Hooks.**
    - `LiveStepRunner` wraps the workflow's runner. It calls the inner runner under the same step name with the same function, so a DBOS replay is unchanged. Results and exceptions pass through.
    - `GatedSession._trace` publishes each action with its host only.
    - `build_engine` makes one board and hands it to the sessions, the workflow and the console.
  - **Console.**
    - `/live` and `/live/state` require a signed-in member and are scoped to them.
    - Labels come from fixed text.
    - Company and job names go into the page with `textContent` or on canvas only.
    - The page meets the console CSP: an external module script, external CSS, `el.style` only from JS, and same-origin assets.
  - **Vendored files (see NOTICE):**
    - three.js 0.170.0, from the npm tarball, whose sha512 was checked against the registry's `dist.integrity`. It is a single file with no imports. The `'three'` imports of `GLTFLoader` and `BufferGeometryUtils` are rewritten to the bundled path.
    - KayKit City Builder Bits, from its GitHub repository pinned to commit `6397691`, CC0.
    - Kenney Mini Characters and Fantasy Town Kit, CC0.
    - The models use external textures only, because the CSP would block `blob:` and `data:` loads. About 2.2 MB in total.
  - **Checked.**
    - Headless Chromium on a preview console with fictional data: idle, during the demo, and at phone width.
    - No console errors and no CSP violations.
  - **Game pace.** A director plays queued steps one at a time.
    - **Speed:** about 2.8 s per step at Normal, with Slow and Fast too. The hero walks to the shop first.
    - **Never skipped:** repeats of the same action merge into one step ("×N"). Only a live backlog over 25 steps is played faster; a demo or a replay never is.
    - **Effects:** each step has its own animation (reading, crafting, typing, a jump on submit), a casting bar over the hero (n/6), sparkles, "+XP" pops, levels and a camera that eases in while the hero works.
    - **Replay last run** plays the newest run back, up to a 15-minute gap and at most 80 steps. Steps older than 3 minutes on page load go to the log and are not animated.
  - **Not yet seen:** a real run animating live. Today's jobs had finished before this page existed.
  - Tests: `engine/tests/spine/test_live_view.py`, `engine/tests/console/test_live_view.py`, plus a session test in `engine/tests/browser/test_session_secrets.py`.
- **Mail monitor: marketing and account mail raised alerts.** Seen live: a course provider's "Confirm your application to learn …" mail became an "Action needed" alert (the model's label), as did a social network's "verify your new device" mail. A shop's "Cyber Monday offer" mail could have become an "Offer". A job portal's "6-digit Code for your application" mail was not recognised as a code mail.
  - **Rules (`mail/rules.py`).** Account-security notices (new device, password reset, sign-in alert) are noise, matched in the subject only, since real application mail can carry "Forgot your password?" in its footer. "Black Friday" and "Cyber Monday" count as promotions. Every verdict says whether the mail is bulk: a `List-Unsubscribe` header or `Precedence: bulk`, from a sender that is neither an ATS nor LinkedIn (their application mail carries the same headers).
  - **Monitor (`mail/monitor.py`).** Mail is weighed against the member's own jobs in any state (`matching.relates_to`, which also counts a match that names several jobs). Bulk mail about none of them is stored as `other` unless it is an offer, interview, assessment or recruiter message, so QA3 recall is untouched. "Action needed" is kept only for one of the member's jobs or from an ATS or LinkedIn; otherwise it is also stored as `other`. An `other` event raises no alert and moves no job. It is still stored, so the model never classifies it again on the next tick.
  - **Model step.** The labels now say that a discount is never an offer, that action needed means a job the candidate applied to, and that marketing, courses and account notices are `other`.
  - **OTP phrases.** "N-digit code" and "N-digit PIN" count as code mail.
  - Checked on the live mailbox (read-only, rules only): the shop promo, the portal code mail and both account notices are now noise, and the course mail is flagged bulk. The eval set has 4 new samples, and the rules score 105 of 105.
  - Tests: `engine/tests/mail/test_rules.py`, `engine/tests/mail/test_monitor.py`.
- **Codes texted to the phone and authenticator-app codes (B4, B5).** `fill_otp` takes a `channel`: `email` (the default, unchanged), `sms` or `authenticator`; the last two give codes only. Every check that can refuse runs before a read is charged:
  - the page must ask for that kind of code, and a wrong channel is refused naming the right one;
  - the source must be set up;
  - for SMS, the site must have a name its texts can be matched to.
  
  Each code is typed by the engine through the same `_enter_otp` path as emailed codes: masked in evidence, traced as `[secret]`, and it confirms an engine-made account.
  - **Authenticator (`vault/totp.py`).** RFC 6238 with the standard library only. A setup key (base32, or an `otpauth://` link with its algorithm, digits and period) is kept per account as `portal/<host>/totp`, with all its parameters. The account is found with `find`, never created. A code about to expire is typed from the next period. Errors never quote the key. `PortalAccountBook.remove` deletes the key as well. Tests: the RFC 6238 Appendix B vectors for SHA-1, SHA-256 and SHA-512, each with its own seed length.
  - **Texts (`snoozehire/phone/`).** `TextCodes` polls the member's readers until the code arrives or the 5-minute window closes, and checks the kill switch and pause before every read (H7).
    - `MacMessagesReader` reads an iPhone's forwarded texts from `~/Library/Messages/chat.db`. It opens the file with `mode=ro`, never `immutable`, so the write-ahead log, where the newest texts are, is read too. It decodes `attributedBody` and needs Full Disk Access.
    - `ForwardedTextReader` reads an Android forwarder's mail through the new `ImapSmtpConnector.fetch_mail_from`: exactly one address, sender domain authenticated, a required subject word, never `[SnoozeHire]` notices.
  - **Which text counts (`phone/codes.py`).** The text must:
    - name the site: the company's name, the employer domain's label, or the job platform, only when the page is on it. Identity providers (LinkedIn, Google, Apple, Microsoft and others) never count.
    - not be a money or account-alert text;
    - carry exactly one code next to a code word, within that word's sentence, after masked numbers ("ending in 1234") are dropped.
    
    Only the newest such text is read, and an unclear one never falls back to an older code.
  - **Config and console.** `phone_codes` holds `mac_messages`, `messages_db`, `forwarded_from` and `forwarded_subject` (the subject word is required with the address); everything is off by default. The settings page gains:
    - a "Phone codes" section. It checks whether Messages can be read, inside the console process (Full Disk Access is per app), and only while that reader is on.
    - an authenticator column for portal accounts. The key is a password field and is never echoed, flashed or audited.
  - **Model instructions.** `APPLY_INSTRUCTIONS` names the channels. When a site offers a choice, the model takes e-mail; when no code is found, it parks the job (`needs_code`).
  - **Seen live:** Gmail puts no `Authentication-Results` stamp on mail an account sends to itself. 8 of 8 such mails on the member's mailbox had none. A forwarder that sends from the member's own mailbox would therefore be skipped. The config refuses `forwarded_from` equal to `mail.address`, and the docs ask for a separate sending address. The check was not loosened.
  - **Not yet checked live:** reading a real forwarded text from Messages; it needs Text Message Forwarding and Full Disk Access on the member's Mac.
  - Tests: `engine/tests/phone/`, `engine/tests/browser/test_session_phone_codes.py`, `engine/tests/console/test_phone_codes.py`, plus additions to `test_connector_otp.py` and `test_portal_accounts.py`.
- **A job moved off LinkedIn ignored the member's allowed sites on its first run.** `offsite_job` takes the company site's approvals. `AdapterApplyExecutor` reads them from the same `FileSiteApprovals` the workflow uses, which `build_engine` now builds once. Test: `test_a_moved_job_uses_the_sites_the_member_allowed_for_the_company_site`.
- **Answers that the resumed jobs still missed (seen live).**
  - **Long option lists.** A country list on a SuccessFactors page was cut to 60 options by the page snapshot, so the member's country was not offered. The snapshot and the session now keep 300 options. When no answer is found for a question with 60 or more options, `lookup_answer` asks again without the list, and the browser chooses the answer by its label on the page.
  - **Versioned skills.** "How many years of experience with Java 21?" now uses the years recorded for Java: a trailing version ("21", "v3", "2.7+") is dropped before matching.
  - **Notice period 0.** A notice of 0 picks an option such as "Immediately", "0 days" or "No notice" when the question offers one.
  - **Labels ending in a colon.** SuccessFactors ends every label with a colon ("Country/Region of Residence:"). The rules end at the label's words, so none of them matched: even "Country:" got no answer, while "Country" got the profile's country. `plain_question` removes a label's leading and trailing marks (`*`, `:`) once, where the answer provider and `lookup_answer` start, so every rule reads the words.
  - **"Country/Region Code".** On SuccessFactors this label sits next to "Phone Number:" and means the phone's calling code. It is answered only from options that offer the calling code ("India (+91)"). As free text, or with options like "IN", it could mean either kind of code, so the member is asked.
  - **Dropdowns asked about without their options.** The audit digests of a live run showed the model sends a dropdown to `lookup_answer` by its ref (`target: "e18"`) with `field_type: select` and no options. It also reworded one label ("Country/Region Code (phone)"). No option could be matched, so the job parked on two questions the profile answers, twice. Now:
    - the gated session keeps each choice field's label and options from its last `observe`, by ref (`field_choices`);
    - `ActiveRuns.field_choices` reaches only the caller's own session (TM9), through a local protocol, so the `ApplySession` contract is unchanged;
    - `lookup_answer` tries the question as asked, then with the options the page showed, then under the page's own label. A dropdown whose options are still unknown, or a long list, is asked as free text last, and the browser chooses the answer by its label or refuses it.

    The one-option rule is unchanged: "Country/Region Code" is never typed as "+91".
  - Tests: `engine/tests/resume/test_answers.py` (with the two calls recovered from the audit digests), `engine/tests/spine/test_mcp_tokens_registry.py`, `engine/tests/browser/test_session_gate.py`.
- **Tests run in parallel.** `pytest` now runs on one worker per CPU core (pytest-xdist, `--dist worksteal`). The full offline suite (about 3,100 tests) went from about 6.5 minutes to about 1 minute on the maintainer's Mac. Every test already used `tmp_path` and port 0, so no test needed changing. `-m live` and `--pdb` still run in one process. `-n0` turns parallel runs off.
- **Application-form fields the resume already states (seen live on a SuccessFactors form, once the account step worked).**
  - **Total experience.** A bare "Total Experience" (or "Overall Experience (in years)") label now matches the total-experience rule. Before, the rule needed the word "years". The answer is the full-time years, rounded down, without internships.
  - **Education** (`profile/education.py`). The newest education fact ("B.Tech in Computer Science, Example University") gives:
    - the **degree**, matched with its usual spellings ("B.E./B.Tech", "Bachelor of Technology");
    - the **field** (Major);
    - the **institution** (School/University);
    - the **qualification level** (Graduate, Post Graduate, Doctorate, Diploma), only once the degree's end date has passed.
  - **Fresher / Experienced:** "Experienced" when the fact bank holds a dated full-time role; "Fresher" with internships only.
  - **Currency** (next to the CTC fields): the currency the pay is answered in for the job's country, by code or name ("INR - Indian Rupee").
  - **Rules kept:** a dropdown gets an option only when exactly one option means the answer, trying the written answer, then the level, then the degree's names. Otherwise the member is asked. The member's own saved answers always come first. Personal details no fact states (address, date of birth, marital status) are still asked once.
  - Tests: `engine/tests/resume/test_answers.py`.
- **Account forms (seen live on a SuccessFactors site, after the dropdown fix filled every field).**
  - **Passwords too long.** The generated portal password was `token_urlsafe(18) + "!A1"`, 27 characters, and the site refused it ("Invalid password"; at most 18). `new_portal_password()` makes 16 characters: a capital, a small letter, a digit, a `!`, and letters and digits for the rest.
  - **Create Account mistaken for Submit.** "Create Account" is a `type=submit` button, so the gate made the run press it with `submit_application`. The BF2 check then found no application confirmation and parked the job as an unconfirmed submit, although nothing had been sent.

    The step-advance relaxation now also covers an account form's own button: "Create (an) account", "Register", "Sign up", "Sign in", "Log in", matched in full, only in a form with a password field. The new element fact `password_fields` counts them in the button's form. A name that also says apply or submit, a review step, or the strict setting keep it gated, and the BF2 backstop still runs after it.
  - **Stored passwords kept.** An engine-made account the site has not confirmed keeps its stored password, so a site that did create it is never locked out. The one record whose site refused the old password was removed through Settings, and the next run makes it again.
  - Tests: `engine/tests/browser/test_rules.py`, and `engine/tests/browser/test_session_gate.py` (a real page with a create-account form).
- **The live view became a living, interactive town.** The member found it static and unresponsive.
  - **Code:** `console/static/live/live.js` was one 1,372-line file. It is now native ES modules (no bundler, still `script-src 'self'`): `core`, `world`, `shops`, `hero`, `townsfolk`, `traffic`, `effects`, `hud`, `director`, `interact` and `panels`.
  - **Living:**
    - day and night from the local clock (`?hour=` for checks), with night lights and fireflies;
    - drifting cloud shadows, the fountain's spray, swaying trees and bunting, birds that scatter;
    - cars that stop for walkers;
    - four Kenney townsfolk (CC0, same colour map as Claude);
    - Claude's life between runs (plaza, bench, mailbox, sleep at night), with the next apply run over home;
    - new jobs built with scaffolding, a flag and fireworks for an application, amber for a job that needs the member, shutters for a closed job, and a pigeon with the mail.
  - **Interactive:**
    - pan, zoom, pinch, quarter turns, double-click to fly, and keys;
    - **Follow Claude** comes back after 20 s of no input or when a new job starts;
    - hover tooltips;
    - cards for a shop, Claude and the mailbox, and a jobs list;
    - signs show only for the jobs that matter (or all when zoomed in) and never overlap.
  - **Actions** use the existing Needs attention and Run controls routes with the CSRF token from a `<meta>` tag. `_respond` and `control` answer `{ok, message}` JSON when asked (`wants_json`), and keep redirecting for the console's own forms.
  - **`/live/state` adds:**
    - per job: the waiting question, the site it may allow, the fresh-budget offer and its AI turns (a read-only `BudgetReader` port on `PolicyService.budget_status`);
    - `world`: kill switch, apply pause, model aliases, the next apply, discovery and mail runs (member crons in their zone; `croniter` now declared), and today's mail by category (a `MailCounts` port on `inbox_events`, counts only).

    These slower fields are cached for 30 s, so the 1 s poll during a run does not load the engine. The page polls every second during a run, every 5 s otherwise, and never while hidden.
  - **LiveBoard** has two kinds from outside a run:
    - `mail`, from `SqlInboxEvents.add`: the category only, never a subject or a sender;
    - `found`, from `DiscoveryRunner(on_new=...)`.

    `active()` skips them, so mail never makes a job "being worked on".
  - **Deviation from the plan:** no stars at night. The isometric camera never shows the sky, so fireflies light the plaza instead.
- **Applying inside Naukri.** Naukri's Apply click sends the application; the recruiter's questions come after it in a chat drawer. Built in the member's own signed-in browser only (Naukri's internal API needs a forged signed header: ruled out).
  - **Gate:** `begin_submit` / `settle_submit` hold a pressed Submit open while the site asks its questions and record it once (a confirmation an answer brings up is the press's outcome; closing the session while held records `unknown`; `submit_status` reads `unknown` while held). `#apply-button` on naukri.com is a Submit (`SITE_SUBMIT_IDS`, keyed to the id); Naukri's apply call is in `SUBMISSION_ENDPOINTS`. A 403/406/429 answer to that call (the page shows only a generic error) means nothing went out: the key is released and the caps refunded.
  - **Adapter** `adapters/naukri.py`: page checks before Apply (signed out, closed, already applied, "Apply on company site" moves the job to the employer's page), then the drawer: saved answers only; a question without one is skipped with the drawer's own Skip and kept for the member (`profile/waiting.py`, listed in Needs attention); errors after the press settle, never park. Off by default (`naukri.enabled`), and while off it still claims Naukri pages so none falls to a model run.
  - **Budgets:** `naukri_applications_per_day` 15 (charged in the key's authorisation), `naukri_actions_per_day` 150 through `NaukriMeter`, 240 s between Apply clicks. **Deviation from the plan:** the plan said "plus jitter"; requirements §5.3 forbid random pacing, so the gap is fixed. Naukri's daily-limit and warning pages are walls; a warning pauses applying. Naukri pages skip the plain-HTTP posting check.
  - **Discovery:** `naukri_search` reads Naukri's ordinary result pages in the member's browser; JobSpy no longer searches Naukri by default.
  - **Console:** an optional Setup step signs in to Naukri (the `nauk_at` cookie shows the status) and turns applying on.
  - **Tests:** fictional Naukri-style pages served over HTTPS on loopback (Chromium opens the name over HTTPS only; a throwaway certificate): `engine/tests/browser/test_naukri.py`, `test_naukri_units.py`, `test_session_submit.py` (held submits), `engine/tests/discovery/test_naukri_search.py`, `engine/tests/console/test_setup.py`, `test_attention.py`. Not verified on the real site yet (status matrix: untested).
- **Found while finishing a SuccessFactors application** (a live run that reached the form):
  - a checkbox, radio or text box is never a "scripted control", so a declaration's label saying "confirm" no longer makes it a Submit;
  - the snapshot walks open shadow roots (a UI5 date picker kept "Date of Birth" out of sight); form, dialog and click checks cross them too;
  - an option starting with the answer wins over one containing it ("Graduate/University", not "Post Graduate"), in the provider and the browser;
  - "No Selection" counts as a placeholder, so the free-text fallback runs;
  - **a run's dropdown options never reached `lookup_answer`**: the run registers the spine's recorder, which did not pass `field_choices` on. Fixed, with a test on the real wrapper.
- **CAPTCHA cool-down (never solving).** Seen live: a DataDome check parked a job at night; the instant retry, meant to open the visible window and hand the check to the member, ran in the background browser again because another job's tab kept it busy, so no alert ever went out (none in the whole log).
  - `spine/cooldown.py`: each CAPTCHA or bot wall the engine met is a strike against the site (counted once per park); strike *n* rests the site `captcha_cooldown_hours[n-1]` (6 h, 24 h), then the job is unparked before an apply run, one per site; while a site has recent strikes an apply run starts at most one of its jobs; after the last rest its jobs wait for the member. LinkedIn and Naukri are excluded (their checks pause applying, S7).
  - Sites that showed a check open in the visible browser from the start, remembered on disk (it was in memory only, lost on every restart).
  - A job that needs the visible window waits up to `visible_wait_seconds` (300) for the browser to be free, so the window really opens and the handoff can alert the member.
  - Tests: `engine/tests/spine/test_cooldown.py`, `engine/tests/browser/test_visible_fallback.py`.
- **T7 turn budget enforced by the engine.** A step told `--max-turns 38` made 68 tool calls; the job ended at 131 of its 100 turns. The tool server now serves no more calls than the application has turns left (`StepSpec.max_tool_calls`), and parks the job on its budget past that.
  - **Tests:**
    - `engine/tests/console/test_live_city.py`;
    - `engine/tests/core/test_live_mail.py`;
    - `engine/tests/discovery/test_runner.py` (`on_new`);
    - `engine/tests/console/test_live_browser.py`: slow-marked, a real uvicorn server and headless Chromium with SwiftShader. The town loads without a script error, Claude's card opens on click, and a question answered from a job card resumes the job with the answer. Without WebGL the test checks the fallback list and skips.

### 7.1 Fix before the live checklist
1. ~~No production switch for `browser.live`.~~ Fixed (§7.0).
2. **PyPI name `snoozehire` is not registered.** Until the owner registers it, `uv tool install snoozehire` could resolve someone else's package. Until then, install from the checkout.
3. **CI never ran on Windows or Ubuntu,** and there is no nightly Postgres job, although ADR-0009 calls for one. The Postgres code paths have never executed.
4. **HTMX is not vendored** (`console/static/` has only `app.css`). Every page works as plain forms; partial updates switch on once a pinned `htmx.min.js` is added.
5. **No spike reports.** Stage 1's exit asks for `docs/spikes/Sx.md`; none exist. `docs/architecture.md` §8 records what the build verified for S1 and S4.
6. ~~The QA3 live eval cannot run.~~ Fixed (§7.0). QA2 still has no real-model live test.

### 7.2 Low-severity review findings not taken into the fix rounds
- **T6:** no end-to-end time limit per job; only one tier-2 step is capped at 30 minutes, and a BF6 escalation starts another.
- **R2:** no changed-DOM fixture test for a tier-1 adapter.
- **C9:** cover letters and "why us" answers are unreachable.
- **E1:** the answers submitted are not persisted per opportunity.
- **OS3:** no changelog and no tagged-release workflow.
- **H6:** with auto-submit off, Resume re-fills in dry run and parks again; there is no per-job approval.
- **A8:** the company cap is missing from the plan-step precheck (the job is tailored before refusal and parks as "wait for tomorrow"), and from the console's confirm-submitted charge.
- **O6/S6:** bounce and reply handling trusts unauthenticated mail. A forged "Undeliverable" mail can suppress a contact and push the bounce rate toward the pause.
- **Outreach replies** reach the classifier and the stored snippet without `scrub_text` or the OTP/reset-mail guard the mail monitor uses.
- **WhatsApp webhook:** a chunked POST without `Content-Length` is read fully before the size check.
- **TM6:** duplicate Tailscale logins are not refused (first match wins), and rebinding a login is not audited.
- **Outreach batch:** a failing opportunity is logged and retried forever with no park, backoff or alert.
- **Dead contracts:** `PostingExtra` and `RunContexts` are unused (keys are redefined locally). `resume_tracks`, `applications` and `proposed_adapters` tables are unused, and so is `AuditSink.list_global`.
- **Test fidelity:** `InMemoryPolicy` (used by about 40 test files) differs from `SqlPolicyService` (implied autonomy, run window, dry run, mandatory charges, final-outcome changes). There is no shared behavioural contract suite.
- **Run report:** `JobWorkflow._report(metered=...)` is never passed, so stopped, parked and ATS-failed runs report zero usage in the job report. The `run_logs` row has the real usage.
- **Small doc mismatches:** the `record_usage` docstring says a probe writes nothing, but counter rows are created. `mail.sender_app_password_secret` is missing from `docs/user/configuration.md`. The `fill_otp` link mode was reported as using a raw `page.goto`; this was not re-checked after round 2.
- **Privacy (low):** some tests use role addresses on real registrable domains (for example `acme.co.in`, `globex.co.in`). The privacy guard scans only `engine/src`, `engine/tests` and `testbed`, not `skills/`, `plugin/`, `docs/` or `deploy/`. The full-history privacy sweep found **no owner data**.

### 7.3 Residuals the fixers recorded
- **Dry runs:** a field's own XHR (autosave, upload) still goes out. No step is sent, so real-portal dry runs check step 1 only.
- **Redirect pinning:** off-pin redirects are handled by a backstop, not `route.fetch`, so an unpinned page loads briefly before the session leaves it. Nothing on it is read or trusted.
- **Live behaviour changes:**
  - a confirmation that redirects to an unpinned company site is now `unknown`;
  - an apply link that redirects off the pin parks;
  - frameless popups from concurrent sessions are checked against the newest session's pin.
- **Post-sourced jobs:** no member confirmation before the first submit on an unknown host. Submit is limited to the tenant, not the apply URL's exact host, and the tenant rules are not checked against live portals.
- **Answer provenance:** matched by value, not by question; plain consent boxes may be ticked without a lookup; unticking is not traced; tier-1 fills are not traced.
- **OTP:**
  - plain sign-in code mails are still accepted (needed for B5);
  - `SHARED_HOST_DOMAINS` is hand-curated;
  - `otp_authserv_ids` exists only in `MailServerSettings` (no `MailConfig` field), so members on other IMAP providers cannot set it from config.
  - The approximate `registrable_domain` helpers in `mail/filters.py` and `outreach/addresses.py` are unchanged (they are not on the OTP path).
- **Notifications:**
  - `config.dry_run` also blocks safety self-notices;
  - the LinkedIn warning pause also holds routine alerts and the digest (MONITOR is paused);
  - a global kill switch notifies nobody;
  - `DigestQueue` and WhatsApp `SeenMessages` live in memory.
- **B3:** with account creation on, the engine creates an account at any credential prompt on a host with no stored one. The fix needs the `AccountLookup` contract to know it is on a create-account form.
- **C11:** no run-time DOCX-only detection; no console template upload.
- **H5/T4:**
  - an apply run cancelled by the kill switch keeps its run-log row `running`;
  - collector and mail classifier tokens are not counted;
  - `store export` leaves out the DBOS history (delete removes it).
- **Scheduling:**
  - tick enqueues are not durable (the next tick catches up);
  - the run window gates APPLY only by default, and no default window is shipped.
- **Other residuals:**
  - BF26 slot rationing is not built;
  - O5 follow-ups do not re-attach the resume (by design; same thread);
  - ON1 AI facts awaiting confirmation are lost on a console restart;
  - PV6 screenshots are not compressed;
  - the LinkedIn inbox `inbox_threads` table is not in the PV3 prune.
- **Flaky test:** in one of three round-1 full runs, `test_apply_flow.py::test_discovered_job_is_screened_tailored_and_submitted_exactly_once` parked instead of submitting during an unusually slow run. The park reason was not captured. It passed in every later run, including this report's.

### 7.4 Contract change requests still open
- `IdentityKey.platform_ids`;
- `Opportunity.last_signal`;
- a `browser` section in `SnoozeHireConfig` (see 7.1);
- `last_usage` on the resume protocols;
- `SendStatus.UNCERTAIN` (mail keeps the `uncertain:` prefix);
- promoting the console ports (`MemberDirectory`, `ConfigStore`, `RunController`, `ResumeImporter`, `HealthProbe`) into contracts;
- `SideEffectKind.SEND_NOTIFICATION`, `ModuleName.NOTIFY` and `BudgetKind.NOTIFICATIONS_PER_DAY`;
- WhatsApp settings in `ServerConfig` (today `whatsapp.yaml`);
- `record_usage(run_id=)` (T4 goes through `charge()`);
- a shared network-guard pytest plugin (`testbed/tests/conftest.py` keeps its own copy).

## 8. Manual live checklist

Run these in order on the personal laptop and the team server, with the owner's or a synthetic account. Every `pytest -m live` test skips unless its environment variables are set. Run live tests with `-rs` so the skips are listed, and count a skipped test as not done. On this machine, Playwright downloads may need `NODE_OPTIONS=--use-system-ca`.

**Before you start**
1. Review this report. Let the first CI run finish on macOS, Windows and Ubuntu, and fix any OS-specific failures.
2. Done: the `browser.live` production switch and the QA3 live eval fix (§7.0). Live steps that open real sites need `console serve --live` or `SNOOZEHIRE_BROWSER_LIVE=1`.
3. Register `snoozehire` on PyPI, or install from the checkout (`uv tool install ./engine`). Optionally vendor `htmx.min.js` and add the nightly Postgres CI job.

**Live steps**

| # | Step | How | Pass when |
|---|---|---|---|
| 4 | **S2: `claude -p` with a member `setup-token`, T7 baseline** | `claude setup-token`, then `SNOOZEHIRE_LIVE_CLAUDE_TOKEN=… uv run pytest -m live engine/tests/spine/test_live_claude_code.py engine/tests/deploy/test_live.py::test_real_claude_runs_tool_less_through_the_supervisor`. Check every `[S2]` flag in `ClaudeCodeSettings` (`--tools ""`, `--strict-mcp-config`, `--mcp-config` with a bearer header, `--allowedTools`, `--json-schema`, `--model` per tier) and the JSON result fields. Then run the real-model evals: `resume/test_jd.py::test_live_model_meets_qa4` (needs `SNOOZEHIRE_LIVE_CLAUDE_TOKEN`) and, after the step-2 fix, `mail/test_live.py::test_live_model_classifier_meets_qa3` (needs `SNOOZEHIRE_LIVE_DRIVER=1` plus the token) | Token check passes; baseline ≤40k input per turn; one `get_job` round trip; 3 members' runs in parallel stay isolated; QA3 ≥95% with offer, interview and assessment recall ≥98%; QA4 ≥95% |
| 5 | **S3: noVNC LinkedIn sign-in** | Build the worker image (pinned `CLAUDE_CODE_VERSION`). Sign in to LinkedIn, including 2FA, through the console's noVNC view. Restart the worker. Run `SNOOZEHIRE_CDP_URL=… uv run pytest -m live engine/tests/browser/test_runtime.py` and the keychain test `engine/tests/core/test_vault.py::test_real_os_keychain_round_trip` | The session survives the restart and the engine attaches over CDP |
| 6 | **S5: Tailscale identity** | `tailscale serve` for the console and `tailscale funnel` for the webhook port 8767 only | `Tailscale-User-Login` maps to the member with no separate login; the proxy comes from loopback; Funnel exposes only `/webhooks/whatsapp`; the console refuses Funnel traffic |
| 7 | **S1 on the real server** | Real DBOS on SQLite on Linux. Let a schedule fire on the clock. Kill the engine container mid-job. Read LinkedIn with low caps: `SNOOZEHIRE_LIVE_CDP_URL=… uv run pytest -m live engine/tests/discovery/test_live.py::test_live_linkedin_search_within_budget engine/tests/outreach/test_live.py::test_live_linkedin_read_within_budget` (budget capped at 2 actions) | The job resumes with no duplicate side effect; one LinkedIn job per member and 3 server-wide; the LinkedIn action counter matches the pages loaded; no warning page. Re-capture the LinkedIn search, job, post, profile and inbox fixtures (scrubbed) |
| 8 | **Real-portal dry runs (S4)** | `dry_run: true`. Greenhouse, Lever, Ashby, Workday and 3 unknown portals: `SNOOZEHIRE_LIVE_APPLY_URL=…` (`browser/test_live.py::test_live_gate_marks_submit_in_dry_run`) and `SNOOZEHIRE_LIVE_POSTING_URL=… SNOOZEHIRE_LIVE_PORTAL=…` (BF1). Also JobSpy (`SNOOZEHIRE_LIVE_JOBSPY=1`) and ATS boards (`SNOOZEHIRE_LIVE_ATS_BOARD=greenhouse:<token>`) | The gate refuses raw submits and Enter; pinning holds; walls are detected. Note that a dry run checks only step 1 of a multi-page form. Then do one real submit with `applications_per_day: 1` and check that exactly one application and its confirmation are recorded. Update `docs/user/portal-status.md` and re-capture the adapter fixtures (scrubbed) |
| 9 | **Gmail** | `SNOOZEHIRE_LIVE_GMAIL_ADDRESS=… SNOOZEHIRE_LIVE_GMAIL_APP_PASSWORD=… uv run pytest -m live engine/tests/mail/test_live.py`. Trigger one real portal OTP | Read-only (no `\Seen` change). The OTP mail's `Authentication-Results` from `mx.google.com` shows DMARC or aligned DKIM pass, so the OTP is accepted. Job-alert emails parse (BF21) |
| 10 | **Outreach** | Self-hosted Reacher with outbound port 25: `SNOOZEHIRE_LIVE_REACHER_URL=… SNOOZEHIRE_LIVE_REACHER_EMAIL=…`; `SNOOZEHIRE_LIVE_DNS=1` for MX. Send one cold email to a consenting test address | Verdicts are correct; one email is sent with the tailored resume attached; a follow-up after 5 days; an opt-out reply suppresses the address |
| 11 | **WhatsApp Business setup** | Create the Meta business account and number, get the `snoozehire_alert` template approved (3 body params), point the webhook at the Funnel URL. Run `SNOOZEHIRE_LIVE_WA_TOKEN/_PHONE_ID/_TEMPLATE/_TO … uv run pytest -m live engine/tests/console/test_live.py`. Google Sheets: `SNOOZEHIRE_LIVE_SA_JSON`, `SNOOZEHIRE_LIVE_SHEET_ID` | The verify handshake and `X-Hub-Signature-256` pass; a template alert arrives; `stop` engages the kill switch; the sheet syncs |
| 12 | **Home-server install** | On the Linux box (4 cores, 8 GB, 50 GB): `snoozehire server install`, `server member add`, `vault init-key`, `store migrate`, then `update` and `rollback`. Enable the nightly backup timer. Export the KEK and backup key offline. Turn on automatic security updates and disk encryption. Run `uv run pytest -m live engine/tests/deploy/test_live.py` | Images build with SBOMs and pinned digests; a restore keeps the data; preflight passes |
| 13 | **S6: laptop plugin** | `/plugin marketplace add ayush-devv/dead_job`, `/plugin install snoozehire`, `uv tool install snoozehire`, then `/snoozehire:setup` (with `claude setup-token`) on macOS, Windows and Linux. Run the keep-awake test (`deploy/test_live.py::test_real_keep_awake_helper_starts_and_stops`). With tectonic or pdflatex installed, run `resume/test_render.py::test_latex_compiles_when_a_toolchain_is_installed` | One application completes on each OS; `caffeinate`, `systemd-inhibit` or `SetThreadExecutionState` holds during the window; hook latency is acceptable |
| 14 | **The 2-week pilot** | The team uses it for 2 weeks | Zero duplicates, zero LinkedIn restrictions, T7 met per application, unplanned submits and outages counted. Then tune the caps, measure T2, T3 and T6, write `docs/spikes/Sx.md`, and mark ADR-0001 "Accepted, verified" |
