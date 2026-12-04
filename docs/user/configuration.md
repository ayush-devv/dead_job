# Configuration reference

One YAML file per member holds every setting (G1). It is validated when loaded, and an
error names the exact key and the fix (G2). Changes apply on the next run; no prompt
editing is ever needed.

- Laptop: `snoozehire config path` shows the file; `snoozehire config init` creates it;
  `snoozehire config validate` checks it.
- Team server: each member edits their settings in the console; the file lives at
  `data/members/<member>/config.yaml`.

**Real sites are a process switch, not a config key.** The browser reaches real portals
and LinkedIn only when the engine starts with `SNOOZEHIRE_BROWSER_LIVE=1`: on a laptop,
`snoozehire console serve --live`; on the team server the compose file sets it. Without
it every real host is unreachable (test sites only). Values other than `1`/`0` (or
`true`/`false`, `yes`/`no`, `on`/`off`) are refused at start.

Unknown keys are errors (a typo never gets silently ignored). Write times as quoted
strings (`"23:00"`): an unquoted `23:00` is a number in YAML. Defaults below are the
product defaults; values marked *[A]* are assumptions you may tune.

```yaml
schema_version: 1
member_id: asha
timezone: Asia/Kolkata
searches:
  - name: backend-pune
    keywords: [backend engineer, python]
    locations: [Pune]
locations:
  cities: [Pune, Hyderabad]
  countries: [IN]
run_window:
  start: "23:00"
  end: "06:00"
  timezone: Asia/Kolkata
```

## Top level

| Key | Default | Meaning |
|---|---|---|
| `schema_version` | `1` | Config format version; a newer file than the engine supports is refused (IN4) |
| `member_id` | `local` | Whose workspace this is (TM2). On a laptop it stays `local` |
| `timezone` | system zone | IANA zone for caps, schedules and run windows, e.g. `Asia/Kolkata` |
| `dry_run` | `false` | Do everything except submit and send (H4). The browser never sends a form step in a dry run, so it fills up to the first step it would send and stops there, ready |
| `telemetry` | `false` | Off by default and opt-in only (PV1) |

## `searches` (A1, A2, BF22)

A list; names must be unique.

| Key | Default | Meaning |
|---|---|---|
| `name` | required | A unique label |
| `source` | `linkedin_search` | `linkedin_search`, `naukri_search`, `jobspy`, `job_alert_email`, `ats_board_api`, `company_page`, ... |
| `keywords` | `[]` | Search words; a search needs keywords or companies |
| `locations` | `[]` | Passed to the source's own location filter; results are re-checked (LOC6) |
| `remote` | unset | Ask the source for remote jobs only |
| `recency_days` | `7` | Only postings this recent (1-90) |
| `levels` | `[]` | `intern`, `new_grad`, `sde_1`, `sde_2`, `sde_3`, `senior`, `staff`, `principal` |
| `pages` | suggested | Result pages per run; empty uses the suggestion from your caps (A2) |
| `companies` | `[]` | Target companies for public ATS board APIs (BF22) |
| `enabled` | `true` | Turn a search off without deleting it |

## `locations` (LOC1-LOC7)

| Key | Default | Meaning |
|---|---|---|
| `cities` | `[]` | Target only these cities; empty means any location (LOC1) |
| `countries` | `[]` | ISO codes such as `IN`, `US`, `GB` |
| `remote` | `in_country` | `in_country`, `anywhere` or `none`, independent of cities (LOC4) |
| `unknown_location` | `park` | `park` or `skip` when a job's location can't be found (LOC5) |
| `jd_languages` | `[en]` | Apply only to job descriptions in these languages (LOC7) |
| `spoken_languages` | `[en]` | Skip jobs demanding a spoken language you don't list |
| `extra_aliases` | `{}` | Extra city aliases on top of the shipped table (LOC2) |

## `screening` (A4, BF13-BF17)

| Key | Default | Meaning |
|---|---|---|
| `role_families` | all | `general`, `backend`, `frontend`, `full_stack`, `mobile`, `ml`, `data`, `infra`, `security`, `embedded` |
| `levels` | `[]` | Accepted levels; empty means any |
| `years_ceiling` | unset | Skip jobs asking for more years than this |
| `min_stack_match` | `0.5` | Minimum share of required skills you have (BF15) |
| `pay_floor` | unset | `{min_amount, currency, interval}`; only stated pay can skip a job (BF17) |
| `company_blocklist` | `[]` | Never apply to these companies |
| `bad_words` | `[]` | Skip a JD containing these words (BF14) |
| `bad_word_exceptions` | `[]` | Exceptions to `bad_words` (for example staffing firms you accept) |
| `title_exclude` | `[]` | Skip titles containing these words |
| `allow_clearance_required` | `false` | Allow jobs that require a security clearance |

## `caps` (S1, S6, A8, O5, O7, E2, BF4, R4)

Conservative on purpose. **The LinkedIn number counts every LinkedIn page action across
every module** (search, opening jobs, applying, posts, inbox), not just applications.

| Key | Default | Meaning |
|---|---|---|
| `applications_per_day` | `25` *[A]* | All sources combined |
| `emails_per_day` | `25` *[A]* | Cold outreach emails |
| `linkedin_actions_per_day` | `220` *[A]* | The shared LinkedIn budget (S1) |
| `naukri_applications_per_day` | `15` | Applications sent inside Naukri (at most 50, Naukri's own limit); also counted in `applications_per_day` |
| `naukri_actions_per_day` | `150` | Every Naukri page and action, search and apply alike (S1) |
| `naukri_min_seconds_between_applies` | `240` | The least time between two Naukri Apply clicks; fixed, never random |
| `captcha_cooldown_hours` | `[6, 24]` | How long a site rests after its 1st, 2nd... CAPTCHA or bot check (1-168 each); the job is then retried on its own, and after the last rest it waits for you. Never solved by the engine |
| `captcha_strike_window_days` | `7` | Checks older than this no longer count; the site's pace (one job per run while it has recent checks) returns to normal |
| `post_scans_per_day` | `1` | Hiring-post collector runs |
| `posts_per_scan` | `100` | Posts read per run |
| `inbox_checks_per_day` | `4` | LinkedIn inbox reads (E4) |
| `account_creations_per_day` | `3` | Portal accounts (only with the autonomy switch on) |
| `active_applications_per_company` | `2` *[A]* | Per-company cap (A8) |
| `contacts_per_company` | `2` *[A]* | Outreach contacts per company (O7) |
| `reapply_cooldown_days` | `90` *[A]* | Never re-apply to a company + role within this (A8) |
| `follow_up_days` | `5` *[A]* | One follow-up after this many days without a reply (O5) |
| `ghosted_after_days` | `21` *[A]* | Silence after which an application is "ghosted" (E2) |
| `bounce_pause_rate` | `0.05` *[A]* | Outreach pauses itself above this bounce rate (S6) |
| `email_spacing_seconds_min` | `45` | Minimum gap between outreach emails |
| `email_spacing_seconds_max` | `90` | Maximum gap between outreach emails |
| `otp_reads_per_form` | `2` | Mailbox reads per verification code (BF4, at most 2) |
| `adapter_failures_before_pause` | `3` | Failures in a row of one adapter (across jobs) that mark it degraded and pause applying (R4, H7). A success starts the count again |
| `source_requests_per_day` | `12` *[A]* | Daily requests to **each** non-LinkedIn discovery source: each JobSpy board (`jobspy_naukri`, `jobspy_indeed`...) and each public ATS API (S1). One JobSpy run of one board uses up to 6 |
| `source_request_limits` | `ats_greenhouse: 200`, `ats_lever: 200`, `ats_ashby: 200` *[A]* | Per-source daily budgets that replace `source_requests_per_day`, keyed by source name. Your entries are added to these defaults |

Every request to a source is charged to that source's own counter for your local day
**before** it is made. When a source's budget is spent, discovery stops using it with
`budget_exhausted` until your next local midnight, however many runs start ("run now"
included); other sources carry on.

## `budgets` (T4, T5, T7)

| Key | Default | Meaning |
|---|---|---|
| `max_turns_known_portal` | `15` | Model turns per application on a portal with an adapter |
| `max_turns_unknown_portal` | `40` | Then the job is parked |
| `max_input_tokens_per_application` | `3000000` | Mostly cache reads |
| `max_output_tokens_per_application` | `25000` | |
| `max_baseline_context_tokens` | `40000` | The clean per-run setup must stay under this |
| `max_input_tokens_per_run` | unset | A whole-run budget stop (T4) |
| `model_for_tier` | `cheap: haiku`, `standard: sonnet`, `strong: opus` | Claude Code model per tier (T5) |

## `ats_loop` (C4-C7)

| Key | Default | Meaning |
|---|---|---|
| `target_score` | `90` | Stop retrying at this score |
| `max_iterations` | `3` | Tailoring rounds at most; then the best version is used (C6) |
| `early_stop_on_genuine_gaps` | `true` | Stop when only skills you don't have are missing (C7) |
| `evaluator_weight` | `0.3` *[A]* | Share of the recruiter rubric in the combined score |

## `resume` (ON5, C2, C11)

Also editable on the console's Settings page (the Resume form).

| Key | Default | Meaning |
|---|---|---|
| `tracks` | `[]` | Resume tracks such as backend or AI. Each JD is tailored with the best-matching track (C2); with none, the whole fact bank is used in JD-relevance order |
| `output_format` | `pdf` | `pdf` or `docx`. A portal whose adapter says it takes only DOCX gets DOCX whatever this says |
| `template` | `builtin-ats` | The built-in ATS-friendly template, or the file name of your own `.docx` (needs `output_format: docx`) or `.tex` (needs `pdf` and a TeX toolchain) template in `data/members/<you>/templates/`. When a portal needs the other format, the built-in template renders it. A template that fails to render parks the job |

Each track:

| Key | Default | Meaning |
|---|---|---|
| `id` | required | A unique id: letters, digits and `._:@-` |
| `name` | required | A label |
| `include_keywords` | `[]` | Each one scores 2 when it is in the JD title, plus 2 when it is in the required skills (or 1 when it is only elsewhere in the JD); the highest total wins |
| `exclude_keywords` | `[]` | Any one found in the JD rules the track out |
| `fact_ids` | `[]` | Fact-bank items to lead with, in order |
| `default` | `false` | At most one track; it wins ties and JDs that match no track |

```yaml
resume:
  output_format: pdf
  tracks:
    - id: backend
      name: Backend
      include_keywords: [Python, FastAPI, PostgreSQL, backend]
      exclude_keywords: [PyTorch]
    - id: ai
      name: AI
      include_keywords: [PyTorch, LLM, machine learning]
      default: true
```

## `run_window` (H10, S1)

Optional. **Without a window, the `schedules` below are your active hours** (S1): by
default the full sweep (collector 22:00, discovery 22:30, apply 23:00) runs at night in
your time zone, while the light fresh-jobs search runs every 30 minutes by day, with the
mail monitor, the inbox reads and follow-ups. No window is set by default because a
window holds back every scheduled module, the daytime ones included.

With a window, scheduled runs outside it are deferred, and applying is refused outside
it by the policy layer.

| Key | Default | Meaning |
|---|---|---|
| `start` | required | `"23:00"` (quoted) |
| `end` | required | `"06:00"`; an end before the start runs past midnight |
| `timezone` | `UTC` | IANA zone of the window |
| `days` | every day | Weekdays a window starts on, Monday = 0 |
| `keep_awake` | `true` | Keep the laptop awake while the window is open: on a laptop the running engine (`snoozehire console serve`) takes the system's keep-awake hold (`caffeinate`, `systemd-inhibit` or `SetThreadExecutionState`) when the window opens and releases it when it closes (H10). The display may still turn off |

## `schedules` (H1)

Five-field cron expressions in your time zone.

| Key | Default |
|---|---|
| `apply` | `0 23 * * *` |
| `discovery` | `30 22 * * *` |
| `fresh_jobs` | `*/30 8-21 * * *` |
| `collector` | `0 22 * * *` |
| `mail_monitor` | `*/45 * * * *` |
| `linkedin_inbox` | `0 9,13,18,22 * * *` |
| `follow_ups` | `0 10 * * *` |
| `human_todo` | `0 8 * * *` |

**Daily to-do.** `human_todo` sends one notification each morning listing what only you can do:
CAPTCHA or bot checks (with the apply link), sign-ins (with the `snoozehire vault account add`
command), submits to check in your email and sites waiting for your approval. Nothing is sent
when the list is empty, and it is sent outside the run window too. The same list is shown at the
top of **Needs attention**.

**Applying early.** Recruiters read the first applicants first, so:

* `fresh_jobs` repeats your `linkedin_search` and `naukri_search` searches for jobs
  posted in the **last 3 hours**: one result page each (about one LinkedIn action per
  search, plus one per new job it opens), newest first. It also reads your
  `job_alert_email` alerts. Board scrapers (`jobspy`) and company pages stay in the
  nightly `discovery` sweep, which looks back `recency_days`.
* When a search (`fresh_jobs` or `discovery`) finds eligible jobs, **applying starts
  right away** instead of waiting for `apply`. The caps, the site pacing after a
  CAPTCHA, the kill switch and pauses apply as in the scheduled run; pausing discovery
  pauses `fresh_jobs` too.
* The apply queue runs **newest posting first**: a job found at noon goes ahead of last
  night's backlog in your LinkedIn lane, and with a daily cap the freshest jobs get the
  applications.
* For the fastest route, turn on LinkedIn job alerts for your search (the most frequent
  option LinkedIn offers), sent to the Gmail SnoozeHire reads, and add a search with
  `source: job_alert_email`. Alerts cost no LinkedIn searches.

## `autonomy` (H6)

Fully automatic after setup (Q3), portal sign-in and account creation included. Turn any
switch off to have those jobs parked for you instead. The caps always apply, whatever
these say.

| Key | Default | Meaning |
|---|---|---|
| `submit` | `true` | Submit applications without asking |
| `otp` | `true` | Read verification codes and links from your mailbox and enter them |
| `account_creation` | `true` | Create a portal account when a site needs one (B3), within `caps.account_creations_per_day` |
| `portal_sign_in` | `true` | Sign in to portal accounts kept in the vault (B5) |
| `outreach_send` | `true` | Send outreach emails |
| `allow_employer_domains` | `false` | Opt-in: allow an employer's own other domain without asking (see below) |

### Sites allowed per employer (approve once)

The browser opens only a job's own sites. When an employer's apply flow moves to another
of its domains (an employer's Apply goes from `example.jobs` to a sign-in service on
`example.dev`), the job waits in **Needs attention** with "Allow example.dev for
example.jobs and continue". The approval holds for that employer's jobs only and is
listed on the **Settings** page, where you can remove it.

With `allow_employer_domains: true` the engine allows such a site itself, tells you, and
continues the job, in two cases:

- **The employer's own other domain.** All of these must hold:
  - the employer's apply site is a domain of its own (not a tenant on a job platform);
  - the new domain carries the same name (`example.jobs` and `example.dev`);
  - the name has at least 4 letters and is not a generic word (`jobs`, `login`, `careers`);
  - the new domain is not a shared sign-in service (Okta, Auth0, Microsoft, Google...).
- **The employer's own tenant on a hiring platform**, where apply flows normally go:
  SuccessFactors (`career2.sapsf.com`), Taleo (`acme.taleo.net`), Workday, iCIMS,
  Greenhouse, Lever, Oracle Cloud and similar. Only that exact host is allowed, never
  the whole platform, and also when the browser stopped a click on the Apply link
  before the page changed.

Anything else still waits for your click. Approving a hiring-platform site by hand also
allows only that exact host.

### Jobs that wait on a question

A job stops as "needs answer" when a required field has no answer in your profile or
saved answers. Answer it once in **Needs attention** and it is saved for every later
job. Some of these jobs also clear without you: before each apply run, the engine checks
every such job, and if your answers now give the question (because you answered it for
another job, edited your profile, or a fix taught the engine to read it from your
details), the job runs again by itself. Each job gets one such try per day. **Try again**
reruns a job without saving an answer.

### Portal accounts (BF4, B3, B5)

The engine keeps one account per portal host (for example a company's Workday site,
`acme.wd5.myworkdayjobs.com`). The host and the login go in the account table, and the
password goes in the vault. The engine types the password itself, and no model ever sees
it. Add an account you already have on the console's **Settings** page under "Portal
accounts", or from the command line:

```
snoozehire vault account add acme.wd5.myworkdayjobs.com --email you@example.com
snoozehire vault account list
snoozehire vault account remove acme.wd5.myworkdayjobs.com
```

`add` prompts for the password without echoing it, or reads it from stdin with
`--stdin`. An account kept for a parent domain (`myworkdayjobs.com`) serves every host
under it. The engine signs in while `portal_sign_in` is on (the default). With
`account_creation` on (also the default), a portal that needs an account gets one: it is
created once per host, with your mail address and a generated password, verified through
the emailed code or link, within `account_creations_per_day`, and listed with the
others. Account creation needs the mailbox (`mail.enabled`) for that verification.
Turn either switch off and those jobs are parked as "sign in required" for you.

### Authenticator-app codes (B5)

If you turned on two-step sign-in with an authenticator app for one of your portal
accounts, the engine can type those codes too. On the **Settings** page, under "Portal
accounts", paste the account's setup key: the text the site showed under the QR code
when you set up the app, or the `otpauth://` link the QR code holds. The key goes into
the vault as `portal/<host>/totp`. When a sign-in page asks for an authenticator code,
the engine works out the current code itself and types it. Neither the key nor the code
reaches a model, the trace or the evidence.

Keeping the key on this computer means this computer can produce the second factor, so
add it only for job-site accounts. The engine never turns two-step sign-in on for you.
Removing the account removes its key.

## `phone_codes` (B4)

Some sites text the code to your phone. Two readers can pick it up on this computer.
Both are off until you turn one on; the **Settings** page has a "Phone codes" section.

| Key | Default | Meaning |
|---|---|---|
| `mac_messages` | `false` | Read texts an iPhone forwards to this Mac's Messages app |
| `messages_db` | unset | Path of the Messages database (default: your own `~/Library/Messages/chat.db`) |
| `forwarded_from` | unset | The address an Android forwarder app mails your texts from |
| `forwarded_subject` | unset | A word every forwarded text's subject carries, such as `[SMS]` (required with `forwarded_from`) |

- **iPhone.** On the iPhone, go to Settings → Apps → Messages → Text Message Forwarding
  and turn on this Mac. On the Mac, go to System Settings → Privacy & Security → Full
  Disk Access and turn it on for the app that runs SnoozeHire (the terminal you start it
  from, or the Python a login item runs). Then restart SnoozeHire. The Settings page
  says whether Messages can be read. The database is opened read-only, and only texts
  that arrived after the site asked for a code are read.
- **Android.** Install an SMS-forwarding app that e-mails incoming texts to the mailbox
  in `mail`, from a fixed address and with a fixed word in the subject. A forwarded text
  counts only when it comes from exactly that address, the mail server authenticated
  that address's domain, and the subject has the word. Nothing on your computer is
  opened to the network. The sending address must be a different one from your
  mailbox, such as a second Gmail account the app signs in to. Gmail does not mark mail
  you send to yourself as authenticated, so those texts would be skipped, and the
  setting is refused.

A text is used only when:

- it arrived after the site asked;
- it names the site (the company, the employer's own domain, or the job platform the
  page is on);
- it is not about money (a bank or payment code) or a password reset;
- it has exactly one code next to a word like "code", "OTP" or "PIN".

Codes from LinkedIn, Google, Apple, Microsoft and similar accounts are never used. If no
such text arrives within the code window (5 minutes), the job is parked as "needs code".
When a site offers a choice, the engine picks e-mail.

## `mail` (M1, M3, ADR-0006)

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turn on the Gmail connector |
| `address` | unset | Your Gmail address (required when enabled) |
| `imap_host` | `imap.gmail.com` | |
| `imap_port` | `993` | |
| `smtp_host` | `smtp.gmail.com` | |
| `smtp_port` | `465` | |
| `app_password_secret` | `mail/app_password` | The vault name of the app password, never the password |
| `sender_address` | unset | An optional separate sending mailbox (M3) |

## `outreach` (O1-O7)

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Email hiring-post authors who ask for email |
| `campaign` | `default` | Groups emails for "never twice per campaign" (O7) |
| `reacher_url` | unset | Your self-hosted Reacher, e.g. `http://localhost:8080` (BF24) |
| `require_genuineness_check` | `true` | Company and email domain must match (O2) |
| `send_follow_up` | `true` | One follow-up (O5) |

## `notify` (E6)

| Key | Default | Meaning |
|---|---|---|
| `email_digest` | `true` | A daily summary plus instant mail for offers, interviews, assessments |
| `digest_hour` | `8` | Local hour of the digest |
| `whatsapp_number` | unset | Your number in international format, e.g. `+15550100` |

## `sheet` (E7)

| Key | Default | Meaning |
|---|---|---|
| `google_sheet_id` | unset | A sheet you shared with the server's service account |
| `sync_enabled` | `false` | One-way sync engine -> sheet |

## `evidence` (PV6, BF3)

| Key | Default | Meaning |
|---|---|---|
| `keep_confirmation_screenshots` | `true` | |
| `keep_error_screenshots` | `true` | |
| `compress_pages` | `true` | Saved pages are gzipped |
| `trace_retention_days` | `30` *[A]* | Step traces older than this are deleted by the engine's daily maintenance pass |

## `privacy` (PV3)

| Key | Default | Meaning |
|---|---|---|
| `third_party_retention_days` | `180` *[A]* | Other people's personal data older than this is deleted: recruiter contacts with no recent email, outreach messages, inbox events (emails and LinkedIn messages) and their action items, the recipient address kept with old send grants, and old sent-log entries |

The running engine prunes once a day; `snoozehire store prune --member <id>` does it on
demand (`--days` overrides the setting for that run). Opt-outs (the suppression list) are
kept for good, so nobody who asked not to be contacted is emailed again, and the hashed
idempotency keys stay, so nobody is emailed twice.

## `storage` (ADR-0009)

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | per-OS user data dir | Where the database and evidence live |
| `database_url` | SQLite in `data_dir` | A SQLAlchemy URL (Postgres is optional) |

## `console` (TM5, ADR-0007)

| Key | Default | Meaning |
|---|---|---|
| `mode` | `laptop` | `laptop` or `server` |
| `host` | `127.0.0.1` | Laptop mode must stay on localhost |
| `port` | `8765` | |

## `naukri`

Applying to jobs that apply **inside** Naukri, in your own signed-in SnoozeHire browser.
Jobs whose Naukri page only says "Apply on company site" move to the employer's site
and are applied to there whatever this says.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turn on in Setup, once you are signed in to Naukri. While off, Naukri jobs wait in Needs attention |

How it works, and what to expect:

* On Naukri the **Apply** click sends the application at once; the recruiter's
  questions come after it, one at a time. SnoozeHire answers them from your saved
  answers and presses Naukri's own "Skip this question" for one it has no answer for.
  The application still goes out; the question is listed under "Questions waiting for
  your answer" in Needs attention, so you answer it once for the next jobs.
* A job is `submitted` only on Naukri's confirmation page. Anything else after the
  Apply click is `unknown`: check it on Naukri (My Applications), then mark it in Needs
  attention. It is never retried on its own.
* Caps and pacing come from `caps` (`naukri_applications_per_day`,
  `naukri_actions_per_day`, `naukri_min_seconds_between_applies`). When Naukri says its
  own daily limit is reached, the job waits for tomorrow. A CAPTCHA, "unusual
  activity" or a block pauses applying until you release it on Run controls; it is
  never worked around.
* Search Naukri with a saved search whose `source` is `naukri_search`: it reads
  Naukri's ordinary result pages in your browser, within `naukri_actions_per_day`.
* Automated use may go against Naukri's terms of use. Keep the caps low.
