# Team server guide (admins)

A small trusted team (up to about 10 people) shares one self-hosted server. Each member
applies for **their own** jobs with their own resume, LinkedIn, Gmail and Claude Code
token. The admin installs and updates the server and adds members, but has **no UI or API
path to members' secrets or private data** (TM6). That guarantee is enforced by the
application, not cryptographically against someone with root on the machine: see the
[threat model](../security/threat-model.md).

## 1. The machine

- A home or office Linux machine (ADR-0002): 4 cores, 8 GB RAM, 50 GB SSD for about 5
  members. Ubuntu LTS is assumed. A residential or office connection is safer for
  members' LinkedIn accounts than a datacenter IP.
- Docker Engine with the Compose v2 plugin; your user in the `docker` group.
- [Tailscale](https://tailscale.com/download), signed in (`sudo tailscale up`). The
  server needs **no open public ports**.
- Full-disk encryption is recommended. Turn on automatic security updates.

## 2. Install

```sh
uv tool install snoozehire
snoozehire server install --accept-terms          # default dir: ~/snoozehire-server
```

`install` checks Docker, Compose and Tailscale, then creates:

- `data/keys/kek.key`: the **key-encryption key** that protects every member's secrets;
- `secrets/backup.key`: the key that encrypts backups;
- `compose.yaml`, `.env`, `workers.json` and `data/server.yaml` from `server.json`.

It pulls the engine and worker images for this version, **pins the digests** it
received, and starts the stack. Re-running it never replaces keys or data.

**Back up the keys right away, offline and separately from backups:**

```sh
snoozehire server export-keys /media/usb/snoozehire-keys
```

Without `kek.key`, stored secrets (tokens, app passwords) can't be decrypted.

## 3. Expose the console over Tailscale only

```sh
snoozehire server tailscale          # prints the commands
sudo tailscale serve --bg --https=443 http://127.0.0.1:8765
```

Members open `https://<server>.<tailnet>.ts.net/` from a device on the tailnet. They are
identified by their Tailscale login; there is no separate password.

**WhatsApp alerts and commands (optional).** The only public endpoint is the WhatsApp
webhook. It is its own small app on its own port (8767), never a console route, and
Funnel is enabled per port, so it uses its own HTTPS port with only that path:

```sh
snoozehire server install --webhook-funnel --accept-terms   # records the choice
sudo tailscale funnel --bg --https=8443 --set-path=/webhooks/whatsapp \
  http://127.0.0.1:8767/webhooks/whatsapp
```

WhatsApp is set up once by the admin: put the business number's settings in
`data/whatsapp.yaml` (no secret values), for example

```yaml
enabled: true
phone_number_id: "<the business phone number ID from Meta>"
default_template: snoozehire_alert
```

and store the access token, app secret and verify token in the vault under the
server owner (`whatsapp/access_token`, `whatsapp/app_secret`, `whatsapp/verify_token`).
The engine then sends alerts to each member's `notify.whatsapp_number` and answers the
fixed commands (`status`, `pause`, `resume`, `stop`) from registered numbers only.

Never enable Funnel on the console's port: that would make the whole console public.

## 4. Members

```sh
snoozehire server member add asha --name "Asha Test" --login asha.test@example.com
snoozehire server member add ops --name "Team Admin" --login admin@example.com --admin
snoozehire server member list
snoozehire server member remove asha            # keeps her data; revokes the worker token
snoozehire server member remove asha --purge --yes   # deletes everything of hers
```

Each member gets their own worker container (headed Chromium with a persistent
profile, the noVNC sign-in view, the pinned Claude Code CLI and a run supervisor), their
own volume, an internal network shared only with the engine, and their own token.
Adding a member regenerates `compose.yaml` and restarts the engine so it joins the new
member's network.

The member then finishes setup in the console: resume, roles, cities, salary, their
`claude setup-token`, their Gmail app password, and **signing in to LinkedIn
themselves** in their browser through the noVNC view (including 2FA).

The generated `compose.yaml` starts the engine with `SNOOZEHIRE_BROWSER_LIVE=1`, so the
installed server can reach real sites. Each member's first runs should still use
`dry_run: true`, then one real application with `caps.applications_per_day: 1`, as in
the [quickstart](quickstart.md#start-the-engine).

## 5. Updates, backups, rollback

```sh
snoozehire server update            # pull pinned images -> stop -> backup -> migrate -> restart
snoozehire server rollback --yes    # restore the pre-update backup and previous images
snoozehire server backup            # stop, back up, start
snoozehire server backup --online   # snapshot the database without stopping runs
snoozehire server restore backups/snoozehire-<time>.shbk --yes
```

`update` pulls the new images while the old version keeps running, so a failed pull
changes nothing. It then stops the stack and backs it up, and records that archive as
the **pre-update backup**. If any later step fails it stops: a failed backup starts the
previous version again; a failed migration leaves the stack stopped and tells you to run
`rollback`. `rollback` always restores the pre-update backup (nightly backups never
replace it), which also brings back the previous image digests.

Backups are encrypted (AES-256-GCM) and **never contain** the key-encryption key, the
backup key, worker tokens, `.env`, browser profiles (they hold live sign-in sessions) or
run directories. A restore moves the current data aside instead of deleting it, and
issues a new worker token and VNC password for any member whose files are missing.

### Recovering on a new machine

Backups need the backup key and the stored secrets need the key-encryption key, so keep
the `export-keys` copy safe. On a replacement machine:

```sh
snoozehire server install --accept-terms --no-start          # creates new, unused keys
cp /media/usb/snoozehire-keys/kek.key    ~/snoozehire-server/data/keys/kek.key
cp /media/usb/snoozehire-keys/backup.key ~/snoozehire-server/secrets/backup.key
chmod 600 ~/snoozehire-server/data/keys/kek.key ~/snoozehire-server/secrets/backup.key
cp /media/usb/snoozehire-backups/snoozehire-<time>.shbk ~/snoozehire-server/backups/
snoozehire server restore ~/snoozehire-server/backups/snoozehire-<time>.shbk --yes
```

Browser profiles are not in backups, so every member signs in to LinkedIn again from the
console. Tokens, app passwords and other secrets come back with the database.

For nightly backups, install the systemd user timer in `deploy/systemd/` (it runs
`snoozehire server backup --online --keep 14`).

## 6. Run windows and capacity

Members' jobs run in parallel up to the server limit (default 3) and one LinkedIn job at
a time per member (TM7). Each member's run window is in their own config. Disk grows by
about 3 GB per member per year with the evidence retention policy (PV6).

## Troubleshooting

Start with the health check for the member, inside the engine container (ON7). It checks
the database and schema, their mailbox, their Claude token, the kill switch and caps,
their worker's Chromium over CDP, the PDF toolchain and every adapter, and prints a fix
for each problem:

```sh
docker compose exec engine snoozehire doctor --mode server --data-dir /data --member <id>
```

| Symptom | Check |
|---|---|
| `install` says Docker is not reachable | `docker version`; your user in the `docker` group; log out and in |
| The console says "only reachable through tailscale serve" | Open it via the `ts.net` URL, not the IP |
| A member's runs park with `token_invalid` | They paste a fresh `claude setup-token` in the console |
| LinkedIn shows a warning | Every LinkedIn module of that member pauses itself; the member decides when to resume |
| Address pool overlaps | Re-install with `--network-base` set to a free `/16` |
