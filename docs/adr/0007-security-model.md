# ADR-0007: Security model

- **Status:** Accepted (29 November 2026; delegated by the owner)

## Context
The requirements involved: S3 (prompt injection), SEC1–SEC4, TM6, TM9, PV1–PV6. The system reads untrusted text (pages, posts, emails) and holds valuable secrets: Claude tokens, Gmail app passwords, LinkedIn sessions and portal passwords.

## Decision

**Trust zones**

| Zone | Trust | Holds |
|---|---|---|
| Member devices → console (over Tailscale) | Authenticated people | — |
| **Engine container** | Trusted | Database, key-encryption key, scheduler, MCP tool server, adapters, console |
| **Per-member worker container** | Semi-trusted: it processes untrusted content | That member's browser profile and Claude Code runs only |
| Internet | Untrusted | — |

**Controls**
1. **Model runs have no general tools.** `--tools` and the clean per-member config allow only SnoozeHire's engine MCP tools: no Bash, no file writes, no web fetch, no JavaScript evaluation. Each run gets a **per-job token** scoped to (member, opportunity), and it expires when the run ends.
2. **Secrets never reach the model.**
   - The engine types OTPs and portal passwords (`fill_credential(ref)`), and they're never returned to the model.
   - The member's Claude token is injected only into that member's worker, for the duration of the run.
3. **Envelope encryption.**
   - A **key-encryption key** is a file readable only by the engine container, backed up offline and separately.
   - It protects **per-member data keys**, which encrypt each member's secrets (AES-GCM).
   - Backups contain no plain-text secrets.
   - **Honest limit:** TM6 ("the admin never sees secrets") is enforced **in the application**: there's no UI or API path to them. It isn't enforced cryptographically. Someone with root on the server could reach the key file. This is acceptable for a trusted team, and it's documented.
4. **Injection containment:**
   - Navigation and typing are pinned to the job's domains (ADR-0005).
   - Outgoing email goes only to the allowlist (ADR-0006).
   - Classification and reading runs are tool-less.
   - Skill and adapter changes arrive only as reviewed PRs or diffs (X6), never self-applied.
   - Engine tools validate every input against a schema.
5. **Isolation between members (TM9):** each member's worker is a separate container with its own volume. The CDP port is reachable only from the engine on an internal network. The repository layer scopes every database query by member.
6. **Console access:**
   - The console is served **only over Tailscale** (`tailscale serve`). Members are identified by **Tailscale identity headers** and mapped to SnoozeHire roles, so the sign-in and 2FA come from the tailnet's identity provider (spike check). The console also has CSRF protection and an audit log of every admin and member action.
   - Laptop mode binds to `localhost` with a per-install token.
7. **The only public endpoint** is the WhatsApp webhook via Tailscale Funnel (ADR-0008). Its signature is verified. It accepts a fixed set of commands from registered numbers and is parsed **without any model**.
8. **Supply chain and updates:**
   - Pinned dependencies and image digests.
   - A pinned Claude Code version.
   - Dependency update PRs.
   - `SECURITY.md` with a disclosure contact.
   - The server update command backs up first.

## Consequences
- **Good:**
  - A hostile page or email can at most waste one job's budget. It can't exfiltrate data or send mail.
  - A compromised worker can expose only that member's own browser session.
- **Bad:**
  - Container setup and per-job tokens are more machinery to build.
  - The root-access limit on TM6 has to be documented.
- **Revisit when:**
  - The team includes people who don't trust the admin. Then use member-held keys (a passphrase unlock), at the cost of fully unattended runs.

## Build notes (multi-agent build, integration on 29 November 2026)

- **SEC1 on laptops.** With no OS keychain backend (for example headless Linux), `open_secret_store()` falls back to the encrypted database store, with a key-encryption key file at `<data_dir>/keys/kek.key` (mode 0600, permissions checked on POSIX only).
- **Reserved IDs.** `snoozehire-server` (owner of the server-wide secrets) and `snoozehire-global-probe` are reserved. At integration they moved to `contracts.connectors.RESERVED_MEMBER_IDS`, so every module can refuse them. The admin page now reads the global kill switch with the new `KillSwitch.state(None)`.
- **Notification gating.** WhatsApp alerts are gated by `NotificationDispatcher` (dedupe, kill switch with an exemption for safety kinds, daily cap, audit), not by `PolicyService`. The contracts have no notification side-effect kind yet; that is a deferred change request. Google Sheets sync checks the kill switch directly.
- **S3 domain pinning.** It also covers forms that post off the pinned hosts (see ADR-0005 build notes).
