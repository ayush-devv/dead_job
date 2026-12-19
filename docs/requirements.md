# SnoozeHire: Requirements (Phase 1: Discover)

Status: **LOCKED, v1.0 (29 November 2026).** Every requirement question is answered. Three *how* questions (license, browser runtime, mail auth) are architecture decisions (§10), not requirements. After the lock, changes go only through §12 Change control.
Project name: **SnoozeHire**, package/repo `snoozehire` ("get hired while you snooze"). Chosen 29 November 2026; see Q12.

Legend:
- `[A]`: an assumption not yet confirmed.
- `[?]`: an open question (see §11).
- `[E]`: evidence from a reference prototype. It informs the requirements. The product is a new build, not an extension of it.

---

## 0. The user's plan → requirement traceability

Every line of the user's plan (28 November 2026) maps to at least one locked requirement.

| Plan line (paraphrased) | Requirement IDs |
|---|---|
| Runs inside Claude Code | K1, S5, IN1, IN3 |
| LinkedIn Easy Apply, via the Claude Chrome extension or LinkedIn opened in Claude | A1–A8, IN3, §10.4 |
| LinkedIn job → redirect to the careers page | B1–B6, BF1, BF2 |
| Auto-fill the OTP from email | B4, BF4, M4, S3 |
| App password so the agent can use mail (Gmail, not Outlook) | M1, M3, SEC1, Q7 |
| Get the poster's email and confirm it's genuine (open-source tools) | O1, O2, BF24 |
| Auto-fill the application | A5, B1–B5, ON3, ON8, BF10–BF13 |
| Number of pages is configurable and permanent | A2, G1, G2 |
| Cycle: read JD → tailor → ATS scan like the company's screening → under 90% re-tailor, max 3 | C1–C7, BF18, BF19 |
| Then auto-submit and fill everything | C6, H6, BF2 |
| Skill vs agentic framework, as real architecture | §10.1 |
| Future: Chrome auto apply, Naukri, other portals | X1–X8, BF16, IN3 |
| Passive agent: scan LinkedIn posts. Mail if asked; trigger the apply agent if a link is shared | D1–D5, O1–O7, LOC1 |
| Monitor/tracker: LinkedIn inbox + email + applied-job tracker with proper status | E1–E8, H7 |
| (Later answers) SDE roles in any location; strict city targeting; full scope; fully automatic after setup; best resume after 3 tries + provenance; Gmail only; sheet + WhatsApp alerts; 3 OSes; Pro/Max; non-goals; borrow OSS features; name SnoozeHire | Q1–Q13, LOC1–LOC7, C10, E6, E7, §4.1, §5.3 |

---

## 1. Vision

An open-source job-search agent that runs inside Claude Code. A job seeker installs it on their own machine. It:
- **Finds** jobs, both by searching and by passively collecting hiring posts.
- **Tailors** a truthful resume for each job, then checks it the way a screener would.
- **Applies** through LinkedIn Easy Apply, company careers portals, and more portals added as plugins. This includes handling email verification.
- **Reaches out** to people whose hiring posts ask for an email.
- **Tracks** every opportunity through to an offer, across email and the LinkedIn inbox.

It does all of this while protecting the user's accounts, data and reputation.

## 2. Product principles (these rank above any feature)

| # | Principle | What it means in practice |
|---|---|---|
| PR-1 | **Truthful** | Never invents experience, skills or screening answers. Every resume line traces back to the user's own facts |
| PR-2 | **User-owned, local-first** | All data stays on the user's machine. The project runs no server. No telemetry by default |
| PR-3 | **Safe by default** | Conservative caps. Only the user's own accounts. No anti-bot evasion |
| PR-4 | **Exactly once** | Never applies to the same job twice or emails the same person twice |
| PR-5 | **Extensible by contribution** | A new portal, job source or mailbox is a self-contained contribution with tests. No core change needed |
| PR-6 | **Explainable** | Every action is logged with its reason: why applied, why skipped, why parked |

## 3. Users

| ID | Persona | Needs |
|---|---|---|
| U1 | **Software engineer job seeker** (primary): an individual using Claude Code on their own machine, applying for themselves to **SDE roles in any location** (Q1) | Fast setup, more interviews for less of their time, no account bans, no embarrassing applications |
| U2 | **Contributor** | A clear adapter contract, offline test fixtures, a "portal broke" issue path |
| U3 | **Maintainer** | Small core, tests that catch portal breakage, releases that don't break user data |

| U4 | **Team member** (change log, 29 November 2026): one of a small trusted team (`[A]` ≤10 people). Each applies for **their own** jobs with their own resume, LinkedIn, Gmail and Claude Code token, through one **self-hosted team server** | Their own data kept separate, their own caps, unattended overnight runs without their laptop |
| U5 | **Team admin** | Installs and updates the server, adds and removes members, sees run health. Does not see members' secrets |

**Out of scope:** recruiters or agencies applying for candidates they don't represent, a public multi-tenant SaaS, and any service **hosted by the project** for strangers. Teams self-host their own server (TM module).

## 4. Competitive landscape (checked 28 November 2026, from the projects' own READMEs)

| Project | What it covers | Gaps relevant to us |
|---|---|---|
| **AIHawk** (feder-cr, now `Jobs_Applier_AI_Agent`, MIT, pushed Nov 2026) | A 30-day job library, fit score 1–5, auto-apply on about 16 ATS with a real Firefox. Its CHANGELOG says it's a different program from the earlier AIHawk | LinkedIn isn't mentioned in the current README. Needs a paid AI router key. Can't send from macOS. Its CHANGELOG names a stealth browser (we don't borrow that) |
| **career-ops** (MIT, Claude Code) | Search, verify and track with a Claude Code agent. Never submits and never sends | No auto-apply, no outreach |
| **job-ops** (Commons Clause) / **JobSync** (MIT, MCP server) | Search, tailor and track / tracker | No auto-apply |
| **ApplyPilot** (published Feb 2026, AGPL-3.0) | **Uses Claude Code** plus Playwright MCP. Discovers via JobSpy, Workday portals and career sites. AI fit score 1–10, tailoring, cover letter, auto-apply on Workday, Greenhouse, Lever and iCIMS, Gmail tracking | LinkedIn Easy Apply and Naukri aren't mentioned in its README. The README says job-board passwords are stored in plaintext SQLite and included in LLM prompts, and that Claude runs with permission bypass. Optional CAPTCHA-solver service. Needs Gemini/OpenAI keys plus a Claude Max plan for auto-apply |
| **JobAgent** (PyPI, MIT) | Search snippet: LinkedIn Easy Apply plus Naukri Quick Apply | Not reviewed in depth |
| **Auto_job_applier_linkedIn** (GodsScion) | Search snippet: LinkedIn auto-apply bot | Not reviewed in depth |

**Where this product differs** (accepted at lock, 29 November 2026):
1. **A passive hiring-post collector with verified outreach.** Not mentioned in AIHawk's or ApplyPilot's README.
2. **The LinkedIn inbox and email in one opportunity lifecycle.** ApplyPilot's README covers Gmail only.
3. **LinkedIn Easy Apply, company ATS portals and Naukri in one tool**, through a plugin contract.
4. **Security first.** Secrets live in the OS keychain and never in prompts or logs. OTP access is tightly scoped. Untrusted page text is contained. No permission bypass is needed.
5. **Claude Code is the only AI dependency.** No extra LLM API keys.
6. **The truthful-tailoring guarantee is enforced** through a fact bank (see C3), not just promised.

**Sources (read 28 November 2026):**
- [ApplyPilot README](https://github.com/ibarrajo/ApplyPilot)
- [AIHawk README](https://raw.githubusercontent.com/feder-cr/Jobs_Applier_AI_Agent_AIHawk/main/README.md)
- [JobAgent on PyPI](https://pypi.org/project/jobagent/)
- [GodsScion/Auto_job_applier_linkedIn](https://github.com/GodsScion/Auto_job_applier_linkedIn)
- [Semafor on LinkedIn job bots](https://semafor.com/article/09/12/2024/linkedins-have-nots-and-have-bots)

- Research pass, 28 November 2026: AIHawk docs (`sites.md`, `configuration.md`, `plugins.md`, `CHANGELOG.md`), GodsScion docs, wodsuz/EasyApplyJobsBot, naumov-alex/LinkedIn-AI-Job-Applier-Ultimate, speedyapply/JobSpy, srbhr/Resume-Matcher, xitanggg/open-resume, reacherhq/check-if-email-exists, santifer/career-ops, DaKheera47/job-ops, Gsync/jobsync, berellevy/job_app_filler, plus the GitHub API for licenses and dates.

Re-check these before relying on them: READMEs change.

**Gap confirmed by the research:** none of the projects read describes reading LinkedIn feed posts or the LinkedIn inbox. Dedup is URL-only (ApplyPilot) or unspecified "merge, dedup" (career-ops). Differentiators 1–3 hold.

### 4.1 Features borrowed from other open-source projects (user request, Q13)

These are requirements. Each one adds to the FR it lists. We borrow **ideas only** from AGPL, CC BY-NC-SA and Commons Clause projects. Code reuse is possible only from permissive licenses (MIT, Apache-2.0, BSD), subject to the license decision (Q5).

| ID | Feature | Seen in | Adds to | Priority |
|---|---|---|---|---|
| BF1 | **Check the posting is still open** with one plain HTTP request before the browser starts (Lever, Ashby, Greenhouse, Workable, Workday…), using per-ATS "closed" signs | AIHawk, career-ops | B1, A3 | must |
| BF2 | Count an application as submitted **only when the confirmation URL or text appears**. A form still on screen = `unknown`, not submitted | AIHawk | A6, E2 | must |
| BF3 | **Evidence per application:** screenshot + saved page + step trace with secrets masked. Dry runs keep the same evidence | AIHawk | H5, C10 | must |
| BF4 | Per-portal account table (host → account, password in the OS keychain). **The OTP mailbox is read at most twice per form** | AIHawk (adapted to SEC1) | B3, B4, B5 | must |
| BF5 | A bot wall (403, slider challenge) parks the job as blocked. No retrying around it | AIHawk | B6 | must |
| BF6 | **Stuck detection:** never repeat an action that changed nothing. Escalate a loop to a stronger model once, then park | AIHawk | R2, T4 | should |
| BF7 | **Hard stops on sensitive required fields:** ID numbers, street address, other people's details, qualifications or employers not in the fact bank | AIHawk | S4, PR-1 | must |
| BF8 | Fabrication check after tailoring: locked facts plus a banned-word check, with retries | ApplyPilot | C3 | must |
| BF9 | Failure taxonomy: expired / retriable / permanent, with backoff. A scoring error is recorded as an error, never as fit = 0 | ApplyPilot | R3, H3 | should |
| BF10 | **Q&A bank** with list, stats, export and import. A new question is asked once, then saved. Overwriting needs an explicit flag | ApplyPilot, GodsScion | ON8 | must |
| BF11 | When the agent can't answer confidently, or the profile lacks the information, park the job. Never guess or answer randomly. Amended by ADR-0012: preference questions (relocation, shifts, expected pay, ...) are answered by the AI and flagged for the member's review; facts are still never guessed | GodsScion, naumov | ON8, S2 | must |
| BF12 | **Answer unit converters:** lakhs ↔ annual, monthly ↔ annual, notice days ↔ weeks/months, currencies | GodsScion | ON4 | must |
| BF13 | **Work-authorization answering in order:** sponsorship → authorized → citizenship, per country, with phrase lists, used both for answering and as a hard filter | GodsScion, career-ops, job-ops | ON4, A4 | must |
| BF14 | Skip rules: bad words in the JD or company "About" (with exceptions such as staffing firms), clearance required, title-exclude words, company blocklist | GodsScion, AIHawk, wodsuz | A4 | should |
| BF15 | **Stack-match filter:** weighted skills / experience / role match, with a minimum tech match (for example ≥50%) | JobAgent | A4 | should |
| BF16 | **Multi-board discovery including Naukri**, and multi-country: tell "blocked" apart from "zero results", keep the direct apply URL. No proxies | JobSpy | X1, F | must |
| BF17 | **Salary parsing:** source (direct / description / estimated), interval, currency, annualized, for the salary filter | JobSpy | A4, G1 | should |
| BF18 | **Deterministic ATS score in code** (weighted keyword, skills, title, sections, dates) that **lists missing keywords the master resume already has**. That list is the truthful target for the retry loop | Resume-Matcher (Apache-2.0) | C4, C5, C7 | must |
| BF19 | **PDF parse check** with an open parser: extractability, reading order, contact info, headings | Resume-Matcher, open-resume | C8 | must |
| BF20 | Ghost and repost detection, reported as observations, not verdicts | career-ops | A4, E1 | should |
| BF21 | **Import jobs from LinkedIn job-alert emails** in Gmail: discovery with no LinkedIn page loads | career-ops | X1, S1 | should |
| BF22 | **Search public ATS job-board APIs** for a list of target companies (Greenhouse, Lever, Ashby boards), with no LLM calls and no LinkedIn risk | career-ops | X1 | should |
| BF23 | Follow-up schedule, with reply classification written back into the tracker | career-ops, job-ops | O5, O6 | should |
| BF24 | Email verification before every cold email: reachable / risky / invalid / unknown, catch-all, role address, disposable, MX. Needs outbound port 25 | Reacher | O1, O2 | must |
| BF25 | A manual-apply queue for failed links, and a skip log with reasons. Nothing is dropped silently | wodsuz, naumov | H5, E7 | should |
| BF26 | A daily Easy Apply budget that rations the slots (GodsScion's docs cite about 25/day; unverified with LinkedIn) | GodsScion | S1 | should |
| BF27 | Candidate reusable MCP servers: `mcp-jobspy`, Resume-Matcher MCP, JobSync | those projects | §10 reuse | nice |

## 5. Scope

### 5.1 Modules
| Code | Module | Source |
|---|---|---|
| ON | Onboarding and profile | Needed for an open-source product |
| A | Apply: LinkedIn Easy Apply | User's plan |
| B | Apply: company careers portal (incl. OTP and account) | User's plan |
| C | Tailor and screen loop (max 3, target 90) | User's plan |
| D | Passive collector (hiring posts) | User's plan |
| O | Outreach (email the poster when asked) | User's plan |
| E | Monitor and tracker (email + LinkedIn inbox + status) | User's plan |
| M | Mail connectors (Gmail; Outlook is a possible future connector) | User's plan ("app password"), Q7 |
| LOC | Location and language targeting | User (28 November 2026) |
| TM | Team and self-hosted server deployment | User (29 November 2026) |
| X | Extension SDK (sources, portals, mail) | User's plan ("future: Naukri, Chrome auto apply, others") |
| G | Configuration (pages, queries, caps…) | User's plan ("pages, permanent") |
| H | Run control (schedules, locks, recovery, dry run) | Needed for unattended use |

### 5.2 Release scope
**Answered (Q2, 28 November 2026): no phased releases.** The whole system in §5.1 is designed and built as one scope: requirements, then architecture, then build.

### 5.3 Non-goals (confirmed by the user in Q13, 28 November 2026; they protect users and the project)
- CAPTCHA solving or third-party solver services. A CAPTCHA parks the job; the engine retries it after a rest or skips it, and never asks the user to solve it (change log 20 Dec 2026).
- Bot-detection evasion: fingerprint spoofing, stealth plugins, proxy rotation, multiple accounts.
- Bulk scraping of LinkedIn profiles, or importing bought or third-party email lists.
- Fabricating or "enhancing" resume content.
- Any service hosted *by the project* for the public. Teams self-hosting their own server is in scope (TM, change log 29 November 2026).
- Cold email beyond the per-user caps.

**Seen in other projects and explicitly NOT borrowed** (research, 28 November 2026):
- CAPTCHA solvers (CapSolver) and "click the checkbox CAPTCHA like a person".
- Stealth or undetected browsers (undetected-chromedriver, selenium-stealth, Patchright, "anti-detect" Playwright forks).
- Proxy round-robin and user-agent overrides.
- Randomized "humane" waits presented as evasion. Normal pacing for rate limits is fine.
- Answering failed questions randomly, or auto-"yes" on every checkbox.
- Plaintext passwords in files, databases or prompts.
- `--bypassPermissions`, or running with no human checkpoints at all.
- Using a scraper's harvested `emails` field as an outreach list.
- SMTP proxies "for volume".

These would turn a personal assistant into an abuse tool, put users' accounts at risk, and invite legal action against the project.

---

## 6. Functional requirements

### ON: Onboarding and profile
| ID | Requirement |
|---|---|
| ON1 | One command inside Claude Code starts guided setup. **The user provides:** resume, interested roles, target locations (LOC), preferred salary, and the few answers that can't be inferred. **The agent then reads the resume** (script + AI) to pull out everything else (skills, years per tech, education, links) and asks the user to confirm. After setup, the system goes fully automatic: apply, monitoring sheet, cold mail (Q3). `[A]` Setup ≤10 minutes |
| ON2 | Import the resume (PDF, DOCX, LaTeX, Markdown) into a structured **fact bank**: every role, bullet, skill, metric and date, with its source |
| ON3 | A profile and standing-answers wizard: contact, work authorization, notice period, current and expected pay, relocation, preferred cities, years per skill. The voluntary EEO / diversity questions default to "prefer not to say" `[A]` |
| ON4 | **Location-agnostic (Q1).** The user sets target countries, cities and remote preference. **Country packs** add the fields, sources and answer formats each country needs: India (CTC, notice period, Naukri), US (work authorization and sponsorship, voluntary EEO questions), UK/EU (right to work, GDPR consent checkboxes), and more as contributions. Work authorization is recorded **per country**, and eligibility depends on it (A4) |
| ON5 | Several resume tracks (for example backend, AI, full-stack), each with selection rules |
| ON6 | Connect accounts: LinkedIn (the user signs in themselves in the browser), mail (M), optionally Naukri |
| ON7 | A `doctor` / health-check command: browser session, mail connection, PDF toolchain, caps, adapter versions |
| ON8 | **Learn once.** An uncovered screening question is asked once (interactive run) or parked (unattended run). The answer becomes a standing answer |
| ON9 | **SDE-specific profile:** tech stack with years per language/framework, GitHub, portfolio, LeetCode/Codeforces (optional), level (intern / new grad / SDE I / II / III / senior / staff), and open-source contributions. All of it goes into the fact bank |
| ON10 | **Import prior application history** (CSV, or a pasted list of companies and roles) during setup, so the agent never re-applies to jobs the user applied to before installing |
| ON11 | The profile, fact bank and standing answers can be edited at any time. Changes are versioned, and later tailoring uses the latest version. C10 records which version each application used |

### A: LinkedIn Easy Apply
| ID | Requirement |
|---|---|
| A1 | Saved searches (keywords, location, recency, experience, remote) |
| A2 | **Configurable, persistent page count per search.** The default is suggested from the caps (`sizing.md` §1); the user can override it |
| A3 | Open each job, wait for the lazy-loaded description, extract the structured fields |
| A4 | Screening rules: SDE role family only (backend / frontend / full-stack / mobile / ML / infra…), level match, years required, required tech stack vs the fact bank, country/city/remote, work authorization for that country, pay floor, company blocklist, already applied, per-company cap |
| A5 | Fill the multi-step modal from standing answers, then upload the tailored resume |
| A6 | Submit, then verify the "submitted" state before logging it |
| A7 | Re-check state right before Submit: the job page and the tracker |
| A8 | **Re-apply cooldown:** never re-apply to the same company + role within N days of applying or being rejected, and respect the per-company cap per period `[A]` N = 90 days, ≤2 active applications per company. Applies to every source, not just LinkedIn |

### B: Company careers portal
| ID | Requirement |
|---|---|
| B1 | Follow the external Apply link, detect the portal (Workday, Greenhouse, Lever, Ashby, iCIMS, SmartRecruiters, Taleo, unknown…), load its adapter |
| B2 | Unknown portal: try the generic flow, then **propose** a new adapter or playbook (see X6) |
| B3 | Create a portal account when needed (on by default since 30 Nov 2026; can be turned off). The password is generated and stored in the OS keychain |
| B4 | **Email OTP / verification link.** Fetch it only from the expected sender domain, only in a short window after the request, only for the portal open right now, and enter it. `[A]` The OTP goes from the mail connector to the browser without entering the model's context where technically possible |
| B5 | Sign in to existing portal accounts using credentials from the keychain (on by default since 30 Nov 2026; can be turned off) |
| B6 | On a CAPTCHA, a 2FA push, or an upload the network blocks: park the job with its reason and prepared materials. A CAPTCHA or bot check never calls the user in: one on a sign-in or create-account form skips the job at once; any other rests and is retried, and once the site runs out of rests its jobs are skipped (change log 20 Dec 2026) |

### C: Tailor and screen loop
| ID | Requirement |
|---|---|
| C1 | Extract from the JD: required vs nice-to-have skills, synonyms, years, level, location, work mode |
| C2 | Pick the best resume track for the JD |
| C3 | **Tailor using fact-bank items only.** Reword, reorder and emphasize; never add a skill, metric, title or date that isn't there. Each output line maps to a fact-bank ID (machine-checkable) |
| C4 | **"AI scan" screener** that approximates a company's resume shortlisting: a deterministic keyword/parse check plus an LLM recruiter rubric. **The model that tailored the resume must not grade its own output.** No tool can reproduce a specific company's screening, because vendor rankers aren't public |
| C5 | If the score is under **90**, re-tailor and re-scan, **at most 3 times**. Log the score of every iteration |
| C6 | **After 3 loops, submit the highest-scoring version, whatever its score** (Q4). There's no floor. Job-fit screening (A4) still runs *before* tailoring |
| C7 | **Stop early** when only genuine gaps remain (required skills missing from the fact bank). `[E]` About half of jobs are capped below 90 by genuine gaps, so loops 2 and 3 can't help them |
| C8 | The output PDF is ATS-parseable: a real text layer, standard fonts, no text in images. It passes a parse check |
| C9 | Optional cover letter or "why us" answers, under the same fact-bank rule |
| C10 | **Resume provenance per application:** save the exact PDF submitted (file + hash), the score of every iteration, which iteration was chosen, the JD snapshot and keywords, and the fact-bank version (ON11). Link all of it to the opportunity record, so "which resume went to which company" is always answerable (Q4) |
| C11 | **Output formats and templates:** PDF by default, DOCX when a portal asks for it. Render with a built-in ATS-friendly template, or the user's own template (DOCX or LaTeX). C8 applies to every output |

### D: Passive collector
| ID | Requirement |
|---|---|
| D1 | Find recent hiring posts on LinkedIn: post search ("hiring" + role + recent), or feed scrolling, within caps (S1) |
| D2 | Classify each post: hiring or not, role fit, years, location, and call to action (job link / "email me" / "DM me" / "comment") |
| D3 | Route: job link → A or B. "Email me" → O. "DM me" or "comment" → park for the user `[A]` |
| D4 | Save every post seen, with its decision and reason, for dedup and audit |
| D5 | Flag scams: pay-to-apply, requests for ID documents, personal-domain "HR" with mismatched claims, messenger-only contact. Never act on these |

### O: Outreach
| ID | Requirement |
|---|---|
| O1 | Find the poster's email: published in the post → pattern guess plus an SMTP-level existence check (for example the open-source Reacher). Catch-all domains count as unverified |
| O2 | **Genuineness check:** the poster's LinkedIn current company matches the post's company **and** the email domain matches that company. Otherwise skip `[A]` |
| O3 | Draft a personal email from fact-bank items and attach the tailored resume |
| O4 | Send automatically (the plan), within caps (S6), with spacing and a single-run lock, and log every send |
| O5 | One follow-up after N days with no reply `[A]` N = 5 |
| O6 | Classify replies: positive / apply-via-careers / rejection / auto-reply / bounce. Honor opt-outs permanently (suppression list) |
| O7 | Never email the same person twice per campaign. Max N contacts per company `[A]` N = 2 |

### E: Monitor and tracker
| ID | Requirement |
|---|---|
| E1 | **One record per opportunity**, linking the job, its sources, resume version, answers submitted, contacts, emails and DMs |
| E2 | **Lifecycle:** discovered → screened (eligible / skipped / closed (BF1)) → prepared → submitted (confirmed, BF2) or `unknown` (submit not confirmed; re-check before any retry) → acknowledged → viewed → assessment → interview → offer / rejected / ghosted (`[A]` 21 days of silence) / withdrawn. "Parked (reason)" can apply at any stage |
| E3 | Email monitor: classify job email and match it to an opportunity |
| E4 | **LinkedIn inbox monitor:** read the LinkedIn messaging inbox directly (recruiter DMs and InMails) on a schedule, within S1 caps. The method (Playwright or another browser runtime) is decided in architecture (Q8). LinkedIn's notification emails are an extra signal |
| E5 | Pull out action items with deadlines: **coding assessments** (HackerRank, Codility, CodeSignal, HackerEarth and others, with link and deadline), take-home assignments, interview scheduling links, "confirm identity", "complete your application" |
| E6 | Notify on high-priority events (offer, interview, assessment, recruiter DM, action needed, parked job). **Channels (Q9): the monitoring sheet itself** (a "Needs attention" view, always on) **and WhatsApp** (optional). Channels plug in through a notifier contract (X3), so others (Telegram, email, desktop) can be added. Constraint: use WhatsApp's official Business/Cloud API, or document clearly that unofficial WhatsApp Web clients break WhatsApp's terms and can get the user's number banned. Decided in architecture |
| E7 | **Monitoring sheet** (Q3/Q9): one row per opportunity with status, company, role, location, source, resume version (C10), ATS score, dates, last signal, next action. Plus a funnel view. **A local spreadsheet by default, with optional Google Sheets sync** (Q9, answered). Export to CSV and JSON |
| E8 | Recruiter replies: not required. Track and notify only `[A]` (not asked for in Q8) |

### M: Mail connectors
| ID | Requirement |
|---|---|
| M1 | **Gmail:** IMAP/SMTP with an app password (needs 2-step verification; `[E]` works as of November 2026), and/or the Gmail API with OAuth. Which one is an architecture decision (§10.5) |
| M2 | **Deferred (Q7: v1 is Gmail only).** A future connector, kept for reference. **Outlook.com / Microsoft 365: OAuth2 is required.** Microsoft's support pages say basic authentication is removed for Outlook.com ([Microsoft support](https://support.microsoft.com/office/outlook-and-other-apps-are-unable-to-connect-to-outlook-com-f4202ebf-89c6-4a8a-bec3-3d60cf7deaef), [modern auth notice](https://support.microsoft.com/en-us/topic/c5d65390-9676-4763-b41f-d7986499a90d)). App passwords are *reported* failing for SMTP (a community thread). IMAP with an app password is unverified. If it's built later, decide who registers the OAuth app (a project-provided public client vs one per user) |
| M3 | Separate roles per mailbox: **receive** (OTP and tracking) and **send** (outreach). Default `[A]`: one mailbox for both, with an optional separate sender that protects the main inbox's reputation |
| M4 | Least privilege: tracking is read-only, OTP reads are scoped (B4), sending goes only to verified contacts on the allowlist (S3) |

### X: Extension SDK
| ID | Requirement |
|---|---|
| X1 | **Source adapter contract:** discover → normalized Job record (title, company, location, JD, apply route, source IDs) |
| X2 | **Apply adapter contract:** detect → fill → submit → verify submitted, with defined outcomes (submitted / parked (reason) / failed (reason)) |
| X3 | **Connector contracts** for mail (M1, M2, future providers), notifiers (sheet, WhatsApp, others) and sheet sync (local, Google Sheets) |
| X4 | Every adapter ships offline fixtures (saved page snapshots, sample emails) and tests that run without network or accounts |
| X5 | A versioned contract. Adapters declare the version they support |
| X6 | The agent can **propose** adapter or playbook updates from what it observed, as a diff for the user or a PR. It never rewrites its own adapters silently (S3) |
| X7 | A public **portal status matrix**: working / broken / untested, with the date last verified |
| X8 | Cross-source identity: the same job found on LinkedIn, Naukri, a post or a company page maps to one opportunity (company + normalized title + requisition ID or job IDs) |

### LOC: Location targeting (user, 28 November 2026)
| ID | Requirement |
|---|---|
| LOC1 | **If the user lists locations (for example Pune, Hyderabad, Gurugram), target only openings in those locations.** Applies to every source: search queries, the post collector, outreach. With no list, any location is allowed (Q1) |
| LOC2 | Normalize names and aliases before matching: Gurugram = Gurgaon, Bengaluru = Bangalore, Hyderabad = Hyd = Secunderabad. Treat region labels (for example "Delhi NCR") as their member cities. Ship the alias table as data, so contributors can extend it |
| LOC3 | A job listing several locations matches if **any** of them is on the user's list |
| LOC4 | Remote jobs: a separate switch (remote within the country / anywhere / none), independent of the city list `[A]` default: remote within the country of the listed cities |
| LOC5 | When the location is unknown (common in hiring posts): read it from the post, JD or company page. If it's still unknown, park the job, don't apply `[A]` |
| LOC6 | Search queries use the source's own location filter when it has one. Results are always re-checked against LOC1–LOC5, because sources leak out-of-area results `[E]` |
| LOC7 | **JD language:** since jobs can be anywhere, apply only to JDs written in languages the user lists `[A]` default: English. A JD that demands a spoken language the profile lacks is skipped |

### TM: Team and self-hosted deployment (change log, 29 November 2026)
| ID | Requirement |
|---|---|
| TM1 | **Self-hosted team server:** a Linux VPS or home server, always on, installed and updated with one command `[A]` (for example a container compose file). Runs every member's schedules unattended. No laptop needed |
| TM2 | **Per-member workspace**, isolated: profile, fact bank, resume tracks, Q&A bank, config, caps, opportunities, evidence. A member can never read or act on another member's data |
| TM3 | **Each member pastes their own Claude Code token** (from `claude setup-token`). It's stored encrypted, used only for that member's runs, and never logged. Health check plus expiry or invalid-token alerts (E6). There's no shared team token |
| TM4 | **Per-member accounts:** Gmail (app password), LinkedIn and portal accounts. **The member signs in to LinkedIn themselves**, including 2FA, through a remote browser view on the server. The session lives in a persistent, per-member browser profile |
| TM5 | **Member access:** a small **web console** with login for setup (resume upload, preferences, token, Gmail, LinkedIn sign-in), the monitoring sheet, parked items, run now, pause, and the kill switch (H7, H8). WhatsApp gives alerts and simple commands (E6) `[A]` |
| TM6 | **Roles:** a *member* sees only their own data. An *admin* manages members, server health and updates, and sees run health in aggregate, **never members' secrets or private data** `[A]` |
| TM7 | **Server scheduler:** each member has their own run window (H10). Runs happen in parallel across members, one at a time within a member's LinkedIn account (S1). Caps and budgets are per member |
| TM8 | **Local mode stays supported:** a single user can run the same engine on a laptop as a Claude Code plugin with their own `/login` (IN1–IN3) |
| TM9 | **Isolation between members:** each member's job runs in its own process or sandbox with only that member's secrets, so a hostile page in A's run can't reach B's tokens, mailbox or browser profile (S3, SEC1) |

### G: Configuration
| ID | Requirement |
|---|---|
| G1 | One persistent config: searches, page count, cities, years ceiling, pay floor, blocklist, per-company cap, daily caps, ATS threshold (90), loop max (3), schedules, autonomy switches |
| G2 | Validated on load with clear errors. Changes apply on the next run with no prompt editing |

### H: Run control
| ID | Requirement |
|---|---|
| H1 | Schedules for each module (apply, collector, monitor) |
| H2 | Single-writer locks and idempotency keys on every side effect (submit, send, account creation) |
| H3 | Resume after a crash, a closed laptop or an expired session, without repeating side effects |
| H4 | Dry-run mode for every module: everything except submit and send |
| H5 | Run report: applied, skipped by reason, parked by reason, errors, tokens/cost |
| H6 | **Autonomy switches per action** (submit, OTP, account creation, portal sign-in, outreach send). **Default after setup: fully automatic** (Q3), account creation and portal sign-in included. Each switch can be turned off. The safety caps (S1, S6) always apply |
| H7 | **Kill switch and auto-pause.** One command stops every module immediately. Each module also pauses itself and notifies the user (E6) on any of these: a LinkedIn warning or restriction (S7), the bounce threshold (S6), the budget stop (T4), or repeated adapter failures (R4). Repeated failures of an adapter whose portal is known hold only that portal's jobs, not all of apply (change log, 4 December 2026) |
| H8 | **User commands** inside Claude Code: setup, status, run now, pause / resume, review parked items, resolve a parked item, export, delete, doctor |
| H10 | **Run window and keep-awake** (change log, 29 November 2026): a configurable active window (for example overnight), with the machine kept awake on macOS, Linux and Windows during it, and resume after sleep (H3) |
| H9 | **Resume a parked job.** When the user resolves a parked item (signs in, answers a question, approves an ID upload), the agent continues that job from where it stopped, without redoing finished steps |

---

## 7. Non-functional requirements

### 7.1 Safety and abuse prevention
| ID | Requirement | Placeholder |
|---|---|---|
| S1 | **Protect the user's accounts on every source.** LinkedIn's [User Agreement](https://www.linkedin.com/legal/user-agreement) restricts bots and automated access (verify the current wording in its "Dos and Don'ts"), and Naukri and other boards have their own terms. Daily caps, pacing and active-hour windows (in the user's time zone) are on by default, **per source** | `[A]` ≤25 applies/day, ≤1 post scan/day of ≤100 posts, and **one shared LinkedIn budget of all page actions across modules** (≈220/day at the cap, `sizing.md` §1), with normal pacing. **Not validated against LinkedIn's real limits.** Ship low |
| S2 | Truthfulness is enforced by a machine check (C3), not by trust | Hard |
| S3 | **Prompt-injection containment.** Steps that read untrusted text (posts, JDs, pages, emails) can't trigger sends, can't read arbitrary mail, and can't change adapters or config. Outbound email goes only to verified contacts on the allowlist | Hard |
| S4 | Scam safety: never pay, never upload ID documents without explicit approval, never install software from a page | Hard |
| S5 | Works within Claude Code's permission system, with documented allowlists. **Never needs permission bypass** | Hard |
| S6 | Outreach limits: daily cap, spacing, opt-out honored, pause automatically if bounces exceed a threshold | `[A]` ≤25/day, pause above 5% bounces |
| S7 | **Account-health detection:** recognize LinkedIn (and other sources') warning, "unusual activity", restriction or re-verification pages. On detection, pause every module using that account (H7), notify, and never try to get around it | Hard |

### 7.2 Security
| ID | Requirement |
|---|---|
| SEC1 | Secrets (Claude Code tokens, mail credentials, portal passwords, LinkedIn sessions, OAuth tokens) live in the OS secret store on laptops (macOS Keychain, Windows Credential Manager, Linux Secret Service). **On the team server** (no desktop keychain) they live in an **encrypted secret store**: encrypted at rest, decrypted only inside that member's job process, and kept out of backups in plain form. Never in files, logs, transcripts or prompts |
| SEC4 | **Team server hardening:** HTTPS only, member login (with 2FA `[A]`), rate-limited login, an audit log of admin and member actions, encrypted backups, automatic security updates |
| SEC2 | A published threat model covering hostile pages, hostile emails, hostile posts, malicious contributed adapters, and a stolen laptop |
| SEC3 | `SECURITY.md` with a disclosure process. Pinned dependencies. Contributed adapters are reviewed and can't reach secrets beyond what their contract grants |

### 7.3 Privacy and data protection
| ID | Requirement |
|---|---|
| PV1 | Local-first. No project-operated backend. Telemetry off by default and opt-in only |
| PV2 | The docs say plainly what reaches the model provider through Claude Code (JD text, resume, form content) and what never should (secrets, OTPs where avoidable) |
| PV3 | Third-party personal data (recruiter names, emails, messages) gets a retention limit, plus delete and export commands. The docs note the user's obligations under GDPR / India's DPDP Act when emailing people |
| PV4 | One command exports all data, and one deletes it |
| PV5 | The docs warn that job-search data passes through whatever device, network and Claude account the user runs it on (including managed work devices) |
| PV6 | **Evidence retention** (change log, 29 November 2026): keep confirmation and error screenshots (compressed), gzip saved pages, expire step traces after `[A]` 30 days. About 3 GB a year instead of about 16 GB raw (`sizing.md` §5) |

### 7.4 Reliability
| ID | Requirement |
|---|---|
| R1 | Exactly-once submits and sends, across overlapping runs. `[E]` Overlapping runs once sent duplicate emails |
| R2 | When the DOM changes or a selector breaks: park and log. Never guess-click |
| R3 | Every opportunity is always in a known lifecycle state, even after a crash |
| R4 | Breakage is detected: a run marks an adapter as degraded after repeated failures, and the status matrix reflects it. While it is degraded, that portal's jobs are held except one per apply run, whose success lifts the hold (change log, 4 December 2026) |

### 7.5 Performance, freshness and cost
| ID | Requirement | Placeholder |
|---|---|---|
| T1 | Throughput per run and per day, set by caps | `[A]` 10–25 applications/day |
| T2 | Freshness: apply soon after posting | `[A]` within 48 h |
| T3 | Collector latency: from post to action | `[A]` same day |
| T4 | **Cost visibility:** estimated and actual tokens per run and per application, with a budget cap that stops the run (H7) | Answered (Q11) |
| T5 | **Works on Claude Pro, best on Max** (Q11). A cheap model for screening and classifying, a strong model only for tailoring. Daily caps keep a Pro user within plan limits. Usage is shown per run, with a budget stop (T4) | Answered |
| T6 | Time per application, end to end (screen → tailor loop → fill → confirm) | `[A]` median ≤10 min; never more than 30 min before parking |
| T7 | **Model budget per application** (change log, 29 November 2026): ≤15 LLM turns on known portals, ≤40 on unknown portals then park; ≤3M input tokens; baseline context ≤40k; ≤25k output. See `sizing.md` §3 | `[A]` validate with a Pro pilot |

### 7.6 Portability and installability
| ID | Requirement | Placeholder |
|---|---|---|
| IN1 | Install with one command into Claude Code | `[A]` |
| IN2 | Operating systems: **macOS, Linux and Windows at launch** (Q6). That means OS-specific secret stores (SEC1), path handling, and CI on all three | Answered |
| IN3 | Works in the Claude Code CLI and the desktop app. The browser is the Claude in Chrome extension and/or an automation browser (the user's plan names both). Which one is an architecture decision (§10.4) |
| IN4 | Upgrades never lose user data (versioned data schema with migrations) |
| IN5 | Minimal runtime dependencies. A heavy toolchain such as LaTeX is optional, not required |

### 7.7 Open-source project health
| ID | Requirement |
|---|---|
| OS1 | An OSI-approved license, chosen by ADR in architecture (§10.6). Options: AGPL-3.0 vs MIT / Apache-2.0 |
| OS2 | `CONTRIBUTING`, code of conduct, issue templates ("portal broke", "new portal", "new source") |
| OS3 | CI runs every adapter's offline fixture tests. Semver releases and a changelog |
| OS4 | Docs: quickstart, configuration reference, adapter-writing guide, portal status matrix, safety guide |
| OS5 | **Evals for the AI parts**, run in CI on labeled fixtures: post classification, email classification, JD extraction, the tailoring truthfulness check, and the screener score. A release can't lower these scores (QA1–QA4) |

### 7.9 Quality of AI decisions
| ID | Requirement | Placeholder |
|---|---|---|
| QA1 | **Zero fabricated facts** in any submitted resume, answer or email. The C3 check must pass on every output | Hard |
| QA2 | Hiring-post classifier precision for "email me" routing, so non-hiring posts never get a cold email | `[A]` ≥95% on the eval set |
| QA3 | Job-email classifier accuracy (offer / interview / assessment / rejection / …) | `[A]` ≥95%, with offer / interview / assessment recall ≥98% |
| QA4 | JD extraction accuracy (years, level, location, must-have skills) | `[A]` ≥95% field-level |

### 7.8 Legal
| ID | Requirement |
|---|---|
| L1 | The README and first-run disclaimer say users are responsible for complying with each site's terms, and that LinkedIn prohibits automation, so the account is at risk |
| L2 | No third-party trademarks in the project name or logo |
| L3 | No code copied from projects with incompatible licenses |

---

## 8. Constraints

| ID | Constraint |
|---|---|
| K1 | **Runs inside Claude Code** (from the user's plan) |
| K2 | Uses only the user's own accounts and the user's own signed-in browser sessions |
| K3 | Gmail app passwords require 2-step verification. (Outlook, if added later, requires OAuth2: M2) |
| K4 | Local scheduled runs need the machine awake. Cloud agents can't use the user's signed-in browser sessions |
| K5 | Corporate proxies can block direct-to-cloud-storage uploads used by some portals (Ashby, Jobvite, SmartRecruiters) `[E]` |
| K6 | Development uses a personal laptop, a personal Claude account, personal GitHub and a personal commit email, never the employer's device, account or network (ADR-0002) |

---

## 9. Lessons from the reference prototype `[E]`

| Lesson | Data | Requirement it drives |
|---|---|---|
| A 90% screener score is truthfully reachable for only about half of jobs | In most jobs scoring under 90, the missing keywords were skills absent from every base resume, not wording. Rewording alone could rarely close the gap (keyword-match proxy) | C6, C7. A score under 90 is mostly a fit signal |
| Experience requirements cause most skips | Most skips were "needs 3+ years" or more | A4. Better search targeting gives more than faster applying |
| The same job arrives from several sources | Duplicate requisitions, the same client role via an aggregator | X8, R1 |
| Overlapping runs cause duplicate side effects | Two concurrent outreach runs sent some contacts the same email twice | H2, R1 |
| Sign-in and network blocks dominate "blocked" | Portal sign-ins (big-tech SSO, Workday tenants), and uploads blocked by managed-network proxies | B3–B6, K5 |
| Splitting state across files breaks status tracking | A markdown tracker plus several CSV/xlsx files, with no single record per opportunity | E1 |
| LinkedIn UI quirks | Modals are top-layer `<dialog>`s; the JD lazy-loads and needs a real scroll; search URL filters (`f_E`, `sortBy`) are silently dropped | A3, X4 fixtures |
| LinkedIn message notifications get filtered as noise | A naive inbox filter drops `messages-noreply` mail | E4 |

---

## 10. Decisions deferred to Phase 3 (only the forces are recorded)

1. **Orchestration: skills vs a code-driven agent framework.** Claude Code is already the agent runtime. The question is whether the pipeline order, caps, retries and exactly-once side effects are enforced by **prompts** or by **code**. Forces: R1, S1, S3, S6, H3, X1–X5, testability (OS3).
2. **Packaging:** a Claude Code plugin (skills, agents, hooks, MCP servers) vs a standalone repo plus an MCP server.
3. **State store** for E1 and H2.
4. **Browser runtime:** Claude in Chrome vs an automation browser (Playwright) vs both.
5. **Mail auth:** app password vs OAuth for each provider.
6. **License** (OS1).
7. **Reuse:** port useful pieces of the prototype vs a clean-room build.

---

## 11. Interview log (ordered by how much each answer unblocks)

| # | Question | Answer |
|---|---|---|
| Q1 | **Target users and market for v1:** India-first tech roles, global tech, or any role? | **Answered (28 November 2026): SDE / software-engineering roles only, in any location where jobs exist.** Geography is a per-user setting (target countries, cities, remote), not a product decision. Drives ON3, ON4, ON9, A4, E5, G1 |
| Q2 | MVP scope and release order (§5.2) | **Answered: no v1/v2. Build the full scope**, after requirements and architecture |
| Q3 | **Default autonomy for a new user.** The plan wants full auto. Should a fresh install start fully automatic, or gated until N successful runs? | **Answered: setup collects resume, roles, locations, salary and so on; AI extracts the rest from the resume; then fully automatic** (apply + monitoring sheet + cold mail). See ON1, H6 |
| Q4 | Screener floor: below what score is a job skipped instead of submitted after 3 loops? | **Answered: no floor. After 3 tries, submit the best-scoring resume, and track which resume went to which company** (C6, C10) |
| Q5 | License | **Moved to architecture (ADR).** Forces: permissive (MIT/Apache) lets us reuse code from Resume-Matcher (Apache-2.0), JobSpy (MIT) and Reacher (MIT per its LICENSE file); AGPL would also let us reuse ApplyPilot code but limits adoption |
| Q6 | Operating systems for v1 | **Answered: macOS + Linux + Windows** |
| Q7 | Mail: Gmail and Outlook both in v1? Who owns the Outlook OAuth app? | **Answered (28 November 2026): Gmail only for v1, no Outlook.** Outlook stays a possible future connector through the X3 contract |
| Q8 | LinkedIn inbox: notification emails vs the messaging UI. Recruiter replies: draft or send? | **Answered: watch the LinkedIn inbox directly, using Playwright or whatever suits best** (method chosen in architecture). Replies weren't requested, so track and notify only `[A]` |
| Q9 | Notification channel and dashboard format | **Answered: a local monitoring sheet with optional Google Sheets sync. Alerts go through the sheet and WhatsApp** (official API vs unofficial client decided in architecture) |
| Q10 | "Chrome auto apply" meaning. Browser runtime preference | **Resolved at lock:** it means browser control. The plan names the Claude Chrome extension or LinkedIn opened in Claude. Which runtime is an architecture decision (§10.4) |
| Q11 | Cost: must it work on Claude Pro, or is Max acceptable? A per-run budget cap? | **Answered: works on Pro, best on Max.** Per-run usage report and budget stop |
| Q12 | Project name | **Answered (29 November 2026): SnoozeHire** (`snoozehire`). Unused on PyPI, npm and GitHub, and no product with that name found on the web. It sounds a little like SnapHire (a recruiting tool for employers); accepted. Rejected: "lazy_apply" (clashes with the commercial LazyApply) and "applyloop" (the user wanted a fresher, catchier name). Not a formal trademark search |
| Q13 | Confirm the non-goals (§5.3): no CAPTCHA solving, no detection evasion, no bought or scraped contact lists, no hosted service | **Answered: all four confirmed.** The user also asked us to research other open-source projects and borrow their best features (done: 27 features in §4.1) |

---

## 12. Change control and lock record

**Locked 29 November 2026 (v1.0).**

Pre-lock review added these, all consistent with the plan:
- ON10 import prior applications; ON11 editable, versioned profile.
- A8 re-apply cooldown; C11 output formats and templates.
- LOC7 JD language; H7 kill switch and auto-pause; H8 user commands; H9 resume parked jobs.
- S1 caps per source; S7 account-health detection; T6 time per application.
- OS5 evals; §7.9 QA1–QA4 quality targets; §0 traceability.

**Defaults locked as configurable (`[A]` values):** caps (S1, S6), N days (O5, A8, E2 ghosted), thresholds (QA2–QA4, T6), LOC4 remote default, LOC5 unknown location → park, LOC7 English default, D3 "DM me / comment" → park, E8 no auto-replies, ON3 EEO "prefer not to say", O2 genuineness rule, and U-scope (no agencies). These are product defaults, not open questions. Change one through a change-log entry.

**Rules after the lock:**
1. New or changed requirements get an ID, a date and a reason in the change log below. Architecture may not silently change a requirement.
2. If an architecture decision can't meet a requirement, raise it as a change-log entry, then decide.

| Date | Change | IDs | Reason |
|---|---|---|---|
| 29 Nov 2026 | Lock v1.0 | all | Requirements phase closed |
| 29 Nov 2026 | Project renamed applyloop → SnoozeHire | Q12 | The user wanted a new, memorable name |
| 29 Nov 2026 | **S1 clarified:** the LinkedIn budget counts all LinkedIn page actions across modules (search, JD opens, apply steps, collector, inbox), not just applications | S1 | Sizing §1: about 200–220 LinkedIn actions a day at the cap |
| 29 Nov 2026 | **A2 clarified:** pages per search are suggested from the caps (`ceil(cap ÷ (25 × new_rate × eligible_rate))`); the user can override | A2 | Sizing §1: more pages only spend LinkedIn budget |
| 29 Nov 2026 | **T7 added:** per-application model budget. ≤15 LLM turns on known portals, ≤40 on unknown portals then park; ≤3M input tokens; baseline context ≤40k; ≤25k output | T7 | Sizing §3: measured usage per application swings 10× depending on how the run is organized |
| 29 Nov 2026 | **H10 added:** configurable run window (e.g. overnight) with keep-awake on macOS, Linux and Windows, and resume after sleep | H10 | Sizing §4: about 4 h of machine time a day at the cap |
| 29 Nov 2026 | **F5 added (future direction):** every user runs on their own Claude subscription (Claude Code `/login`), never an API key by default. A future "self-deploy" mode (the user's own server or CI with their own Claude Code token) is allowed only after Anthropic confirms it's within terms. A project-hosted service holding users' subscription tokens stays **excluded** (Anthropic terms + the §5.3 non-goal) | F5, §5.3, SEC1 | The owner's goal; Anthropic legal and compliance page |
| 29 Nov 2026 | **Scope change: team use plus a self-hosted server** (owner's decision). Added U4, U5, the TM1–TM9 module and SEC4; extended SEC1 to server secret storage; the out-of-scope list and the hosted-service non-goal now mean "hosted *by the project* for the public". F5 superseded: self-deploy with each member's own Claude Code token is **in scope for own and team use** (the owner accepts the terms question). One shared team token is excluded (pooled limits, no per-person audit) | U4, U5, TM1–TM9, SEC1, SEC4, §5.3, F5 | The owner wants it for their own and team use, each member with their own token, deployed on the team's server |
| 29 Nov 2026 | **TM1 refined (ADR-0002):** the team server is a home or office Linux machine (4 cores / 8 GB / ≥50 GB) on a residential or office connection, reachable **only over a private network (Tailscale)**, with no public ports. **K6 added:** development happens on a personal laptop with a personal Claude account, personal GitHub and a personal commit email; never the employer's device, account or network | TM1, SEC4, K6 | The owner chose all the recommended location options |
| 29 Nov 2026 | **Clarifications from ADR-0005 to ADR-0011** (architecture closed by the owner's delegation):<br>• **M1:** Gmail uses an app password over IMAP/SMTP. OAuth is deferred.<br>• **E6:** the email digest is added as a zero-setup fallback. WhatsApp uses the official Cloud API only.<br>• **E7:** Google Sheets sync is one-way, through a service account.<br>• **TM5:** console sign-in uses Tailscale identity. On a laptop it binds to localhost.<br>• **TM6:** "the admin never sees secrets" is guaranteed by the application, not cryptographically against root on the server. This limit is documented.<br>• **OS1:** the license is Apache-2.0 with DCO sign-off | M1, E6, E7, TM5, TM6, OS1 | Accepted ADRs 0005–0011 |
| 29 Nov 2026 | **PV6 added:** evidence retention. Keep confirmation and error screenshots (compressed), gzip saved pages, expire step traces after `[A]` 30 days | PV6 | Sizing §5: about 16 GB a year raw vs about 3 GB with the policy |
| 30 Nov 2026 | **B3, B5 and H6 changed:** portal sign-in and account creation are **on by default** (they were opt-in). Each can still be turned off; `caps.account_creations_per_day` (default 3) still applies, and account creation verifies through the B4 mailbox flow | B3, B5, H6 | The owner wants careers-portal sign-in and account creation to run automatically after setup |
| 4 Dec 2026 | **H7 and R4 changed:** when an adapter whose portal is known fails `caps.adapter_failures_before_pause` times in a row, it is marked degraded and only that portal's jobs are held, with a notification; other portals keep applying. One held job is tried per apply run, and its success lifts the hold. An adapter whose portal is unknown still pauses all of apply | H7, R4 | Found live: three Workday failures paused all of apply and left 49 non-Workday jobs waiting |
| 20 Dec 2026 | **B6, BF5 and §5.3 changed:** the user is never called in for a CAPTCHA or bot check. The BF5 visible-window handoff (alert, then wait for the user to solve it) no longer applies to CAPTCHAs or bot walls. A CAPTCHA on a sign-in or create-account form (a password field on the page, or a widget named for login or sign-up) skips the job at once, since the site shows it to every visitor and a rest never clears it. Any other CAPTCHA or bot wall keeps the cool-down (`caps.captcha_cooldown_hours`); when the site has more strikes than rests, its parked CAPTCHA and bot-wall jobs are skipped instead of waiting for the user. A CAPTCHA or bot wall only the apply run's model reported skips its own job (never a strike). None of these parks sends a park alert or appears in the daily to-do; LinkedIn and Naukri checks are unchanged (S7: they pause the account and reach the user). Solving or getting around a CAPTCHA stays a non-goal | B6, BF5, §5.3 | The owner does not want to be pulled in for CAPTCHAs. Found live: a sign-in CAPTCHA on m2p.darwinbox.in rested 6 h, was retried and met the same CAPTCHA |

**Already settled by the user's plan (28 November 2026):** the product *can* auto-submit, auto-fill email OTPs, auto-email posters who ask for email, let the collector trigger applies, use a configurable persistent page count, and run a max-3 tailor/scan loop with a 90 target.
