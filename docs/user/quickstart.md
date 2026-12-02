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

From a checkout instead of PyPI: `uv tool install ./engine` in the repo root.

If `snoozehire` is "command not found" afterwards, uv's tool folder is not on your
PATH yet: run `uv tool update-shell`, then open a new terminal and restart Claude Code
(the plugin starts `snoozehire mcp serve` from the same PATH).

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

### Start the engine

The engine runs inside the console process. Start it in its own terminal window and
leave that window open (closing it stops the engine; runs resume where they stopped):

```sh
snoozehire console serve          # test sites only: nothing real can be reached
snoozehire console serve --live   # real sites: portals, LinkedIn, the posting checks
snoozehire console open           # in another terminal: opens it, already signed in
```

The browser can reach real sites only with `--live` (or `SNOOZEHIRE_BROWSER_LIVE=1`);
`console serve` says which one is on when it starts. Add `--headless` (or
`SNOOZEHIRE_BROWSER_HEADLESS=1`) to keep the engine's browser in the background with no
windows; the LinkedIn sign-in window still opens when you ask for it, since you type
there. A few sites refuse a background browser, or show it a bot check: the engine then
opens that job in a normal, visible window (never a disguised browser), remembers the
site, and goes back to the background when it is done. If a CAPTCHA or check appears in
that window, you get an alert and about three minutes to solve it there yourself; the
engine then carries on (it never solves one). Otherwise the job waits in **Needs
attention**, where a job that ran out of AI steps can also "try again with a fresh AI
budget", and each unanswered question is listed once for all the jobs waiting on it.

**First runs, in this order:**

1. `dry_run: true` in the config: everything except submit and send. Check the tailored
   resumes and the filled answers in the console.
2. One real application: `dry_run: false` with `caps.applications_per_day: 1`. Check
   the monitoring sheet shows exactly one application and its confirmation.
3. Raise the caps a little at a time, and set a `run_window`.

After that SnoozeHire is fully automatic inside your caps and run window (Q3). Each
autonomy switch can be turned off in the config ([configuration.md](configuration.md)).

**Naukri (optional, India).** In Setup, open the Naukri step, press "Sign in to Naukri"
and sign in yourself in the window that opens (SnoozeHire never sees the password), then
turn on applying inside Naukri. Add a saved search with `source: naukri_search` to find
Naukri jobs. On Naukri the Apply click sends the application at once and the
recruiter's questions come after it: SnoozeHire answers them from your saved answers and
skips any it has no answer for (you answer those once in Needs attention). It applies
to at most 15 Naukri jobs a day, at least four minutes apart, and stops at any CAPTCHA
or warning. Automated use may go against Naukri's terms of use: start with one job
(`dry_run: true` first, then one real application) and keep the caps low. See the
`naukri` section of [configuration.md](configuration.md).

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

### Watch it work: the live view

The console's **Live** page shows the engine at work as a small 3D city:
- **The city:** each current job is a shop with the company's name on its sign and a badge for its state (queued, resume ready, working, applied, needs you).
- **The character:** "Claude" walks from the plaza to the job being worked on.
- **The steps:** a speech bubble, a quest log and a running log show each one as it happens, from checking the job is open and reading it, through tailoring the resume (with its ATS score), opening the site, filling the form and entering a code, to submitting.
- **The HUD:** counters for applications sent, jobs waiting for you and jobs queued.
- **Demo:** **Play demo** shows a run with made-up companies; nothing is sent.
- **Pace:**
  - Steps play one at a time at a game's pace, about 45 seconds per job at **Normal**, never skipped. A burst of steps from a real run waits its turn, and repeated actions show as one step ("Typing an answer ×6").
  - Claude walks to the shop first. While working, Claude gets a progress bar over their head, sparkles and "+XP", and a jump when an application goes out.
  - **Slow / Normal / Fast** sets the pace, and **Replay** plays the newest run again.
- **A living town, also between runs:**
  - Day and night follow your computer's clock; streetlights and lanterns come on at dusk.
  - Cars drive the streets and stop for anyone crossing. People stroll, sit on the benches and wave at Claude, and one waits outside a shop that needs you.
  - Between runs Claude strolls the plaza or reads on a bench, and sleeps at home at night. A sign over home says when the next apply run is.
  - A new job found by discovery is built as a new shop. An applied job raises a flag with fireworks. A job that needs you blinks amber. A closed one is shuttered and cleared away.
  - When the mail monitor stores a message, a pigeon brings a letter to the mailbox (a gold one for an interview or offer), and Claude walks over to fetch it.
- **Look around:** drag to move, scroll or pinch to zoom, **Q**/**E** to turn, double-click to fly to a spot. Arrow keys or **WASD** also move. **Follow Claude** (or **F**) brings the camera back, as do 20 seconds without input and a new job starting. The **?** button lists the controls.
- **Act from the town:**
  - **A shop:** click it for its card: status, the steps seen so far, AI turns used and why it waits. The card offers the same actions as Needs attention: answer the waiting question (saved for every job that asks it), **Try again**, **Allow** the site, a **fresh AI budget**, **Resolved, continue** and **Skip**.
  - **Claude:** click for its card: what it is doing, the model, the next apply, search and mail runs, **Run apply now** and **Pause everything** (the kill switch).
  - **The mailbox:** click for today's mail by category, counts only.
  - **Jobs:** lists every shop; picking one flies the camera there and opens its card.

The page reads what the engine does and shows the jobs. Its actions go through the console's own routes with the same checks as the Needs attention and Run controls pages, and it never changes a job any other way. It shows step names, the site's address, ATS scores and the question a job waits on, never a value typed, other page text, or a mail subject or sender. It runs entirely on your computer: the 3D library and models ship with SnoozeHire (three.js, and KayKit and Kenney models under CC0; see NOTICE). Without WebGL it shows the jobs as a plain list. With "reduce motion" set in your system, the town stands still.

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
