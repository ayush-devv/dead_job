# ADR-0008: Web console, monitoring sheet and notifications

- **Status:** Accepted (29 November 2026; delegated by the owner)

## Context
The requirements involved: TM5, E6, E7, H7, H8, Q9 (a sheet + WhatsApp), ADR-0002 (a private server with no public ports), ADR-0004 (Python, Node only if needed).

## Decision
1. **Console: FastAPI with server-rendered pages (Jinja2 + HTMX). No Node build step.**
   - **Pages:**
     - **Setup wizard:** resume upload, roles, cities, salary, Claude token, Gmail, LinkedIn sign-in via noVNC.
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
