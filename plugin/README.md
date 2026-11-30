# SnoozeHire Claude Code plugin (laptop mode)

The laptop driver of SnoozeHire (TM8, IN1, IN3, ADR-0001 option B). The same engine
runs on a laptop with your own `/login`; this plugin adds the conductor skill, slash
commands, the engine's MCP server and a defence-in-depth hook.

## Install

```sh
uv tool install snoozehire            # the engine and the `snoozehire` command
snoozehire --version
```

Then in Claude Code:

```text
/plugin marketplace add ayush-devv/dead_job
/plugin install snoozehire@snoozehire
/snoozehire:setup ~/Documents/resume.pdf
```

## What's inside

| Path | Purpose |
|---|---|
| `.claude-plugin/plugin.json` | Plugin manifest |
| `.mcp.json` | Starts `snoozehire mcp serve` from your installed engine: read-only `status` and `parked_jobs` tools for the conductor |
| `skills/conductor/` | How Claude drives SnoozeHire: hard rules, first-run notice, commands |
| `commands/` | `/snoozehire:setup`, `status`, `run`, `pause`, `resume`, `stop` (kill switch), `parked`, `export`, `delete`, `doctor` (H8) |
| `hooks/hooks.json` | A `PreToolUse` guard (`snoozehire server hook pre-tool-use`) |

## Permissions (S5)

SnoozeHire never needs permission bypass. Each command declares exactly the
`snoozehire ...` invocations it may run in `allowed-tools`; everything else asks you as
usual. The hook is a second layer only: it refuses permission-bypass flags, reading
SnoozeHire's secrets from the OS keychain, touching SnoozeHire's data directory directly
and editing the installed plugin. The engine's own policy checks are the real gate,
because hooks can be bypassed (ADR-0001).

Job runs themselves are fresh headless `claude -p` processes started by the engine, with
no built-in tools and only the engine's MCP tools, so a hostile web page can't make them
run commands or send email.

## The plugin's MCP server

`.mcp.json` runs `snoozehire mcp serve`, the `snoozehire` command you installed above.
Claude Code does not download anything when a session starts, so a new release (or a
look-alike package) is never picked up behind your back: you upgrade on purpose with
`uv tool upgrade snoozehire`. The server is read-only. It lists only `status` (kill
switch, pauses, today's caps) and `parked_jobs`, for one member, and none of the
engine's job tools (`act`, `submit_application`, `send_email`...). Those exist only
inside the engine's own job runs, behind per-job tokens.
