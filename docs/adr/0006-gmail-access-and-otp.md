# ADR-0006: Gmail access, OTP handling and sending

- **Status:** Accepted (29 November 2026; delegated by the owner)

## Context
The requirements involved: Gmail only (Q7), B4/BF4 (OTP), E3 (email monitor), O4/S6 (outreach), M3/M4 (least privilege), SEC1, S3. Unattended runs must not break every week.

## Decision
1. **Each member connects Gmail with an app password** over IMAP and SMTP. It needs 2-Step Verification, is stored encrypted (ADR-0007), and was proven in the prototype.
   - **Gmail API OAuth is rejected for now.** Gmail read scopes are "restricted" and need Google verification for a production app. In Testing mode, refresh tokens expire after about 7 days, so unattended runs would break weekly (per Google's OAuth docs; spike check).
2. **The engine enforces scoping, because an app password can't** (it grants the whole mailbox):
   - **OTP:** an IMAP search for the expected sender domain, received after the request time, read at most twice per form (BF4). The code is extracted by rules in the engine and **typed into the browser by the engine.** **It never enters the model's context.**
   - **Monitor:** the engine fetches only job-related messages (a sender and keyword filter, like the prototype) using `BODY.PEEK`, which never marks mail as read. Classification runs on a **tool-less** cheap-model run with structured output. A hostile email can't do anything, because that run has no tools.
   - **Send:** only `send_email(opportunity, contact)`. It requires a verified contact on that opportunity's allowlist and checks caps and the bounce pause (S6). It's idempotent (a deterministic Message-ID plus a sent-log check before sending), and opt-outs are honoured (O6).
3. **An optional separate sender mailbox** (M3) uses the same connector.

## Consequences
- **Good:** works unattended indefinitely; no Google Cloud project needed per member; OTP and email bodies stay away from tool-capable model runs.
- **Bad:**
  - App passwords are all-or-nothing, so the protection rests on the engine's code and encryption, not on Google.
  - Some accounts can't create app passwords (for example under Advanced Protection or with Workspace policies). Those members can't use email features until an OAuth connector exists.
- **Revisit when:**
  - Google removes app passwords for personal accounts. Then build a Gmail OAuth connector (X3) with one verified project for the team.
  - A member needs a Workspace account that blocks app passwords.

## Build notes (multi-agent build, integration on 29 November 2026)

- **The caller authorises sends.** `ImapSmtpConnector.send` does not call the policy layer. Outreach's sender runs authorise → send → complete. The connector refuses any Message-ID that is not `deterministic_message_id(key, domain)` and never resends a pending (uncertain) message. `SideEffectRequest.recipient` (integration) carries the address, so suppression and the allowlist are checked without parsing the key.
- **Two OTP gates.** The browser's `fill_otp` authorises a `FETCH_OTP` side effect, and the connector's own `PolicyOtpGate` authorises each IMAP read again. They use separate per-form counters (form URL key, and `<opportunity>:<form>`), each capped by `caps.otp_reads_per_form`, so a form still gets at most two reads. This double gate is deliberate defence in depth.
- **Verification links.** A link is accepted only on (a subdomain of) one of the request's sender domains. The testbed's sender `acme-careers.test` was added to `PORTAL_OTP_SENDERS`.
- **Received time.** Received time comes from IMAP INTERNALDATE, not the sender-controlled Date header.
- **Classification.** Rules decide the clear cases, OTP mail never reaches a model, and only open cases go to the tool-less cheap step.
- **M3 separate sender mailbox.** `MailConfig.sender_app_password_secret` names that mailbox's own app password. Without it, `sender_address` must be a Gmail send-as alias.
- **Recipient checks (O6).** Suppression is always checked for known contacts (address or whole domain). The allowlist check (`strict_recipients`) is off by default in the policy service, because outreach enforces its own allowlist (verified address plus the genuineness check).
- **S6 bounce auto-pause.** Outreach pauses when bounces / max(sends, 20) over a 7-day local window exceeds `caps.bounce_pause_rate`, so one early bounce does not pause it.
- **Outreach module notes:**
  - **O2 genuineness:** the poster's current company comes from an optional, budgeted LinkedIn profile lookup, falling back to the post's headline. The email domain must match the company; domains taken from the post itself are never accepted.
  - **"Email me" jobs:** move PREPARED → SUBMITTED when the connector accepts the first email; there is no BF2-style confirmation page for email.
  - **Personal DMs:** non-job LinkedIn DMs are not stored as inbox events (privacy); only thread read state is kept.
  - **Inbox dedup:** the inbox reader deduplicates by thread. `external_id` = `linkedin:<thread>:<digest of the latest message>`, so a new message is a new event.
  - **LinkedIn warning pages:** pause APPLY, DISCOVERY, COLLECTOR and INBOX individually, the modules that use the account, not OUTREACH or MONITOR.
  - **Merged posts:** a post that merges into an opportunity found through another source never parks or skips that opportunity.
  - **Classification:** posts use rules plus a tool-less cheap step, replies are rules first, and LinkedIn DMs use rules only.
- **Outreach send failures.** A connector FAILED status is retried once with the same Message-ID, then completed NOT_PERFORMED and never resent automatically. An exception is completed UNCERTAIN and never retried blindly.
- **Uncertain sends (fixer round 1, R1).**
  - The connector returns `duplicate` only for a Message-ID its sent log has as `sent`. A `pending` entry (an earlier attempt lost its answer after DATA) returns `failed` with the `uncertain:` prefix and no SMTP traffic.
  - Outreach classifies every result with `send_outcome()`. Only a provable failure is retried, and an uncertain result is never recorded as sent, never gets a follow-up and never moves the lifecycle.
- **OTP sender authentication (fixer round 1, B4).**
  - The apply-host scope is the registrable domain from the Public Suffix List (`publicsuffixlist`, bundled). For example, `careers.acme.co.in` scopes to `acme.co.in`, never `co.in`.
  - Shared platforms (`SHARED_HOST_DOMAINS`, for example `docs.google.com`) keep the exact host.
  - A message supplies an OTP only when the topmost `Authentication-Results` header shows a DMARC pass for the From domain, or an aligned DKIM pass. That header must come from a trusted authserv-id (`MailServerSettings.otp_authserv_ids`, default `mx.google.com`).
