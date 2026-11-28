# ADR-0011: Packaging and deployment

- **Status:** Accepted (29 November 2026; delegated by the owner)

## Context
The requirements involved: TM1 (a one-command server install), TM8 and IN1–IN5 (a laptop plugin on 3 OSes), ADR-0002 (a home Linux server with Tailscale), ADR-0004 (Python + `uv`), ADR-0007 (an engine container and per-member worker containers).

## Decision
1. **Monorepo layout** (`ayush-devv/dead_job`):

   | Folder | Contents |
   |---|---|
   | `engine/` | The `snoozehire` Python package: DBOS workflows, policy, MCP tool server, adapters host, console |
   | `adapters/` | Source and portal adapters with offline fixtures |
   | `skills/` | Playbooks, tailoring rules and rubrics, shared by both drivers |
   | `worker/` | Worker image: Chromium, Xvfb, noVNC, the pinned Claude Code CLI, and a small run supervisor |
   | `plugin/` | Claude Code plugin: conductor skill, commands, `.mcp.json` → `uvx snoozehire mcp`, defence-in-depth hooks |
   | `deploy/` | Compose templates |
   | `docs/` | Requirements, sizing, architecture, ADRs |

2. **Team server:**
   - **Install:** `uvx snoozehire server install`. It checks Docker and Tailscale, generates the key-encryption key and `.env`, writes `compose.yaml`, and starts everything.
   - **Members:** `snoozehire member add <name>` adds a **static worker service per member**, with its own volume. The engine never needs the Docker socket.
   - **Engine ↔ worker:** the engine sends runs to a worker's supervisor over the internal network with a per-member token. The supervisor runs `claude -p` with that member's clean config.
   - **Access:**
     - `tailscale serve` exposes the console.
     - `tailscale funnel` exposes only `/webhooks/whatsapp`.
   - **Updates:** `snoozehire server update` takes a backup, pulls pinned image digests, migrates, and restarts.
   - **Images:** `ghcr.io/ayush-devv/snoozehire-engine` and `-worker`, built by CI.
3. **Laptop:**
   - `uv tool install snoozehire`, then `snoozehire doctor --install-browsers`.
   - In Claude Code, `/plugin marketplace add ayush-devv/dead_job` and `/plugin install snoozehire`. The repo doubles as a plugin marketplace.
   - SQLite lives in the user data directory. Secrets use the OS keychain through `keyring`. Playwright's local Chromium is used.
4. **CI (GitHub Actions):**
   - On macOS, Windows and Ubuntu: unit tests, adapter fixture tests, evals (OS5), laptop smoke test.
   - Image builds on Ubuntu, with SBOMs.
   - Nightly Postgres job.

## Consequences
- **Good:** one command for each environment; updates that can be rolled back; no Docker socket in the engine; the plugin and the server share the engine package and skills.
- **Bad:**
  - Adding a member means a compose change and a restart of that worker.
  - Images need maintaining (Chromium and Claude Code updates).
- **Revisit when:** the team grows past about 10 members. Then move workers on demand under a small supervisor.
