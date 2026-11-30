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
   | `plugin/` | Claude Code plugin: conductor skill, commands, `.mcp.json` → `snoozehire mcp serve` (the installed engine, read-only tools), defence-in-depth hooks |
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

## Build notes (multi-agent build, integration on 29 November 2026)

- **The `adapters/` folder.** ADR-0011's `adapters/` folder is realised as `engine/src/snoozehire/adapters/`, so tier-1 adapters import as `snoozehire.adapters`. Learning-loop (X6) proposals target `snoozehire/adapters/proposed/<name>.py`, as diffs written to a proposals directory; nothing is applied automatically.
- **Update order.**
  - `snoozehire server update` pulls and pins image digests while the old stack keeps running, then stops it, backs up (recorded as `pre_update_backup`), migrates and restarts. A failed pull therefore changes nothing.
  - `rollback` always restores `pre_update_backup`, even after later nightly backups.
  - Re-running `update` after a failed migration (instead of `rollback`) would overwrite that backup; a guard is a follow-up.
- **Command paths.** Member management is `snoozehire server member add|remove|list`, and install/update are `snoozehire server install|update`. Module CLI groups are discovered by package name, and deploy owns `server/`.
- **Marketplace manifest.** `.claude-plugin/marketplace.json` lives at the repository root, because the repo doubles as the plugin marketplace.
- **Packaging (integration).** The wheel force-includes `engine/alembic` (as `snoozehire/store/_alembic`) and the repo's `skills/` (as `snoozehire/_skills`), so `uvx snoozehire` and `uv tool install snoozehire` get the migrations and playbooks. The dependency floors are `dbos>=3.7`, `mcp>=2.3` and `mcp-types>=2.3`, with `starlette` direct.
- **Open gaps.**
  - The PyPI name `snoozehire` must be registered by the project before the first public release (owner step). Until then `uv tool install snoozehire` could resolve someone else's package.
- **Plugin MCP entry (review fix).** `.mcp.json` runs the locally installed `snoozehire mcp serve` (read-only stdio server, ADR-0003 build notes) instead of `uvx snoozehire mcp`. `uvx` resolved an unpinned package from PyPI at every session start, and `snoozehire mcp` was not a stdio server. The engine is installed once, on purpose (`uv tool install`), and upgraded the same way.
- **Members (integration).** The console in the engine container reads members from deploy's `data/server.yaml` (`SNOOZEHIRE_SERVER_CONFIG`), which `snoozehire server member add` writes; those entries win over console edits on every start. The tool server binds where the compose file says (`SNOOZEHIRE_MCP_HOST/PORT/ALLOWED_HOSTS`).
- **Gaps from integration, closed in the review rounds** (see `docs/build/BUILD_REPORT.md`):
  - Keep-awake (H10): the runtime's maintenance timer calls `KeepAwakeController.update_any` with every active member's run window in laptop mode (8e147c0).
  - Server-mode runs: each member's `claude -p` runs go to their own worker through `WorkerDriver` and `SupervisorProcessRunner` (`workers.json`), with the worker-reachable `mcp_url` (78019e8, b870693).
  - Kill switch: engaging it cancels in-flight runs, including `SupervisorProcessRunner.cancel_all()` on the member's worker even with no local task (26e3d40, 1866f1a).
