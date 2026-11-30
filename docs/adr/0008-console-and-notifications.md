# ADR-0008: Web console, monitoring sheet and notifications

- **Status:** Accepted (29 November 2026; delegated by the owner)

## Context
The requirements involved: TM5, E6, E7, H7, H8, Q9 (a sheet + WhatsApp), ADR-0002 (a private server with no public ports), ADR-0004 (Python, Node only if needed).

## Decision
1. **Console: FastAPI with server-rendered pages (Jinja2 + HTMX). No Node build step.**
   - **Pages:**
     - **Setup wizard:** resume upload, roles, cities, profile and standing answers, salary, Claude token, Gmail, LinkedIn sign-in via noVNC.
     - **Settings:** caps, run window, autonomy switches.
     - **Monitoring sheet:** a filterable table with CSV and XLSX export.
     - **Needs attention:** parked items with resolve actions.
     - **Run controls:** run now, pause, kill switch.
     - **Admin:** members, health, updates.
   - Authentication follows ADR-0007.
2. **Monitoring sheet:**
   - The console table is the source of truth.
   - **Google Sheets sync is optional and one-way** (engine → sheet). It uses **a service account** that the admin creates once. Each member shares their own sheet with the service account's email.
   - There's no OAuth sign-in flow, so no public callback is needed.
3. **Notifications go through the notifier contract (X3):**
   - **Always on:** the console's "Needs attention" view and the sheet.
   - **WhatsApp:** the **official WhatsApp Business Cloud API**. The admin registers one business number once. Members add their own numbers.
     - Alerts are **approved template messages**, which are needed outside the 24-hour window and carry a small per-message fee; verify current pricing.
     - **Inbound commands** (`status`, `pause`, `resume`, `stop`) arrive at a webhook exposed **only** through **Tailscale Funnel**. The signature is verified, only registered numbers are accepted, and messages are parsed without any model.
     - Unofficial WhatsApp Web libraries are **not shipped**: they break WhatsApp's terms and risk getting the member's number banned.
   - **Email digest** as a zero-setup fallback: a daily summary plus instant mail for offers, interviews and assessments, sent to the member's own Gmail through their connector.

## Consequences
- **Good:** one runtime; nothing public except one verified webhook; members get WhatsApp alerts and can reply with commands; it works without WhatsApp too.
- **Bad:**
  - The WhatsApp Business setup (a Meta business account, a phone number, templates) is a one-time chore for the admin.
  - Templates cost a little per message.
  - An HTMX UI is plainer than a single-page app.
- **Revisit when:**
  - Members want a rich mobile UI. Then add a separate frontend on the same API.

## Build notes (multi-agent build, integration on 29 November 2026)

- **HTMX not vendored yet.** Every page works as plain POST/redirect forms. The `hx-*` attributes and partial responses switch on once `console/static/htmx.min.js` (pinned, with its hash recorded) is added.
- **Self-email alerts.** Email alerts and the digest authorise `SEND_EMAIL` with `ModuleName.MONITOR`, `recipient` set to the member's own address and `SideEffectRequest.self_notice` set (fixer round 1).
  - The policy service grants a self-notice only for the member's configured `mail.address`. It charges no `emails_per_day` (S6) and ignores the `outreach_send` switch. The key is still reserved and the grant audited.
  - **Safety alerts** (kill switch, pause, invalid token; `SAFETY_KINDS`) are `self_notice=safety`. They are mailed at once even with the digest on, and they pass the kill switch and pauses they report (H7). Offers, interviews, assessments and the digest are `routine`, so the kill switch or a monitor pause still blocks them.
  - `build_console` wires the `email` channel into the dispatcher. The engine's own alerts (pauses, the kill switch) reach the dispatcher through `DispatchRelay`, and the run controls no longer send a second alert (`ConsoleDeps.policy_notifies`).
- **WhatsApp and sheet sync.** WhatsApp alerts go through `NotificationDispatcher`. Sheets sync is kill-switch gated with RAW writes. The webhook is a separate small ASGI app for the Funnel port. WhatsApp "resume" never releases the kill switch.
  - The admin sets WhatsApp up once in `<data_dir>/whatsapp.yaml` (`WhatsAppSettings`, no secret values; the tokens live in the vault under the server owner). `build_console` then adds the `whatsapp` channel to the dispatcher (fixer round 1).
  - `console serve --server` serves the webhook app on its own port (`--webhook-port`, 8767 by default). The compose file publishes that port on loopback only, and `tailscale funnel` points there, never at the console's port. `create_app` never mounts the webhook in any mode, even when its dependencies carry one; a test checks that the console has no `/webhooks/*` route.
  - `ConsoleDeps.sheet_sync` is a `GoogleSheetsSync` with the service account key read from the vault at each sync. It does nothing until the member enables `sheet.sync_enabled`.
  - The runtime's maintenance timer also pushes each enabled member's sheet once an hour (`SheetSyncer`, the same sync as "Sync now"). While the kill switch is engaged nothing is written, and the sync is retried on the next tick (fixer round 1).
- **Profile step (ON3, ON4, ON11, BF13).** The wizard's required `profile` step records contact details, work authorization per country (`AuthStatus` → the contract's `authorized` / `citizen` / `needs_sponsorship` flags), notice period, current and expected pay, relocation, preferred cities, years per skill (on the fact bank's existing skill facts) and the EEO answers ("prefer not to say" by default). Each change saves a new profile version, or a new fact-bank version for years; only field names are audited. Settings links to it, and `snoozehire profile show` / `edit` do the same from the CLI. `ConsoleDeps.profiles` and `fact_banks` are the engine's own stores (fixer round 1).
- **Admin page.** It shows aggregate counts only, and reads the global switch with `KillSwitch.state(None)` (integration).
- **Laptop member.** A laptop member missing from the directory is treated as the admin.
- **Wiring (integration).** `snoozehire.app.console.build_console_deps` is the default factory of `snoozehire console serve`. It runs on the real SQL store, policy, audit log and vault, with:
  - `FileMemberDirectory` (`<data_dir>/members.json`);
  - `FileConfigStore`;
  - `EngineRunController`. "Run now" runs any module through the spine's ticker (kill switch, pause and run window checked) and refuses what cannot run (`RunRefused`). Resuming a `needs_answer` park saves the answer to the Q&A bank first. A failed background run is audited and alerted;
  - `EngineResumeImporter`;
  - `EngineHealthProbe`.

  On a laptop the console's startup brings the schema up to date (Alembic, with a backup first when the database holds data), because nothing else in the laptop setup migrates. On a server the schema must exist first: `server install` and `server update` run `snoozehire store migrate`. `ConsoleSettings.data_dir` carries `--data-dir`.
- **Persistence.** `NotificationLog` is the `notification_log` table (`SqlNotificationLog`, migration 0003): alerts, dismissals and per-channel dedupe survive a restart, and old records are pruned with the other third-party data (PV3). The runtime's maintenance timer sends each member's daily digest at `notify.digest_hour`; the digest's key is the local date, so a restart never mails a second one.
- **Still in memory.** `DigestQueue` (items queued for today's digest are lost on a restart) and `SeenMessages` (a WhatsApp retry delivered across a restart can be handled twice; every command is idempotent).
