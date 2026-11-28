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
