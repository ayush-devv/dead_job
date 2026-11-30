# Quickstart

SnoozeHire runs in one of two ways, with the same engine:

- **On your laptop** as a Claude Code plugin, with your own `/login` (TM8).
- **On a small self-hosted team server**, where each member uses their own Claude Code
  token and the server runs overnight without anyone's laptop (TM1). See
  [server.md](server.md).

Read the [safety guide](safety.md) first: SnoozeHire acts on your own accounts.

## Laptop (macOS, Linux, Windows)

You need [uv](https://docs.astral.sh/uv/) and Claude Code, signed in with your own
Claude Pro or Max account.

```sh
uv tool install snoozehire
snoozehire --version
snoozehire doctor --install-browsers   # downloads Chromium, then checks everything
```

The plugin runs this installed `snoozehire` (also as its MCP server, `snoozehire mcp
serve`); Claude Code never downloads it at session start. Upgrade on purpose with
`uv tool upgrade snoozehire`.

In Claude Code:

```text
/plugin marketplace add ayush-devv/dead_job
/plugin install snoozehire@snoozehire
/snoozehire:setup ~/Documents/resume.pdf
```

Setup shows a responsible-use notice and asks you to accept it. Then it:

1. creates your config (`snoozehire config init`) and validates it;
2. imports your resume into a **fact bank** (every role, bullet, skill and date, with
   its source) and asks you to confirm it; nothing you don't confirm is ever used. A
   script reads the resume first, then the AI looks for what it missed (skills with
   years written in prose, unusual layouts). Only facts copied from your own lines are
   offered, the refused ones are listed with the reason, and the AI's facts are saved
   only once you tick them. The AI needs your Claude token: if it isn't saved yet, the
   console's resume step has a "Read it with AI" button for later;
3. asks the few things it can't infer: roles, cities (or "anywhere"), remote preference,
   expected salary, notice period, work authorisation per country;
4. opens the local console (`snoozehire console open`, localhost only) where you add
   your Claude token, your Gmail app password and sign in to LinkedIn yourself.

After that SnoozeHire is fully automatic inside your caps and run window (Q3). Each
autonomy switch can be turned off in the config ([configuration.md](configuration.md)).

### Every-day commands

| Command | What it does |
|---|---|
| `/snoozehire:status` | Caps used today, pauses, kill switch |
| `/snoozehire:run` | Run now (from the console's run controls) |
| `/snoozehire:pause`, `/snoozehire:resume` | Pause or resume one module or all |
| `/snoozehire:stop` | **Kill switch**: everything stops at once |
| `/snoozehire:parked` | Jobs waiting for you, and why |
| `/snoozehire:export`, `/snoozehire:delete` | Export or delete all of your data |
| `/snoozehire:doctor` | `snoozehire doctor`: config, database, mail, Claude token, caps, browser session and profile, PDF toolchain, adapter versions; each problem with a fix |

### Keep the laptop awake

Set a `run_window` (for example `"23:00"` to `"06:00"`). While it is open SnoozeHire
keeps the machine awake with the operating system's own tool (macOS `caffeinate`,
Windows `SetThreadExecutionState`, Linux `systemd-inhibit`) and lets it sleep again
afterwards (H10). Leave the laptop plugged in and the lid open. For a manual run:

```sh
snoozehire server keep-awake --minutes 60
```

If the machine sleeps anyway, runs resume where they stopped without repeating a submit
or an email (H3).

## Team server (summary)

```sh
uvx snoozehire server install --accept-terms
snoozehire server member add asha --name "Asha Test" --login asha.test@example.com
```

Members then open the console over Tailscale to finish their own setup. Full guide:
[server.md](server.md).

## Where to go next

- [Configuration reference](configuration.md)
- [Safety guide](safety.md)
- [Team server guide](server.md)
- [Portal status](portal-status.md)
- [Writing an adapter or playbook](adapter-guide.md)
- [Threat model](../security/threat-model.md)
