# ADR-0002: Where SnoozeHire is developed and where the team server runs

- **Status:** Accepted (29 November 2026)
- **Date:** 2026-11-29
- **Deciders:** project owner (chose all recommended options), architecture partner

## Context

The owner asked to decide **where it's built** before choosing the language or framework: both the development setup and the server location.

Forces:
- **Development setup:** the project is a **public open-source** repo. Developing on a managed (employer or school) device, account or network has three risks:
  - It can expose activity to the device or network owner.
  - Some employment agreements claim code written on company devices or accounts. Each contributor should check their own; this ADR isn't legal advice.
  - Managed networks' proxies often block the direct-to-cloud uploads some portals use (K5).
  
  Public commits also publish whatever email git is set to.
- **Server location:** sizing §8a. Several members' LinkedIn sessions from one **datacenter IP** is a strong automation signal (S1, S7), and proxies or IP rotation are non-goals. Server size: 4 vCPU, 8 GB RAM, ~50 GB disk for 5 members. TM1 needs it always on; SEC4 needs it hardened.
- **Folder hygiene:** paths with spaces break scripts, container mounts and CI paths.

## Options considered

**Development setup**

| Criterion | Personal device + personal accounts | Managed device, personal accounts | Managed device + organization accounts |
|---|---|---|---|
| Separation from the device or network owner | **Full** | Partial | None |
| Public commit identity | Personal or no-reply email | No-reply email (repo-local config) | Organization email published |
| Portal testing (proxies blocking uploads, K5) | Works | Only off the managed network | Often blocked |
| Effort | Set up the machine once | Low | None |

**Team server location**

| Criterion | **Home or office machine** | Cloud VPS | Hybrid (cloud + LinkedIn on laptops) |
|---|---|---|---|
| LinkedIn safety (S1, S7) | **Best:** residential or office IP, normal for several people | Worst: datacenter IP, many accounts | Good |
| Reliability | Home power and ISP | Best | Good, but LinkedIn only while laptops are on |
| Cost | One-time hardware (or an existing spare machine) | ~$10–50 a month (verify) | Server cost |
| Exposure | Private network only (no public ports) | Public IP to harden | Public IP to harden |

## Decision

1. **Develop on a personal device with personal accounts:**
   - A personal Claude Pro/Max login.
   - A personal GitHub account.
   - The GitHub **no-reply email** on every commit, set repo-locally.
   - Portal testing on an unmanaged network.
   - Contributors are asked to do the same (CONTRIBUTING).
2. **The team server is a home or office machine** on a normal internet connection:
   - Linux (`[A]` Ubuntu LTS), 4 cores, 8 GB RAM, ≥50 GB SSD (a mini PC or spare laptop).
   - **Reached only over a private network (Tailscale)**, with no open public ports.
3. **The project folder and paths contain no spaces.** The project folder is `snoozehire`.

```mermaid
flowchart LR
  subgraph site["Home or office network, residential IP"]
    srv["Team server: Linux mini PC, 4 cores, 8 GB"]
  end
  members["Members' laptops and phones on the private network"] -->|"web console via Tailscale"| srv
  srv --> ext["LinkedIn, company portals, Gmail, Claude"]
  dev["Developer's personal laptop: development and local mode"] -->|"git push"| gh["GitHub: public repo"]
  gh -->|"deploy updates"| srv
```

## Consequences

- **Good:**
  - The project stays separate from any employer's devices and networks.
  - Commits carry no private email.
  - Portal tests aren't blocked by managed-network proxies.
  - LinkedIn sees normal residential traffic.
  - The server needs no public exposure, which shrinks the SEC4 attack surface.
  - No monthly hosting cost.
- **Bad / costs we accept:**
  - Uptime depends on home or office power and internet. Mitigation: H3 resume, catch-up in the next window, optionally a small UPS.
  - Several members' LinkedIn accounts from one home IP is still a mild signal, lower than a datacenter IP. Keep caps low and rely on S7 auto-pause.
  - **Inbound webhooks** (WhatsApp commands, OAuth callbacks) need a public HTTPS endpoint, which a private-only server lacks. Options are an outbound-only design or exposing one endpoint (for example via Tailscale Funnel). That's decided in ADR-0008 (web console and notifications).
- **Revisit when:**
  - More than 1 in 10 overnight windows are lost to outages in a month. Then consider hybrid: a cloud server for non-LinkedIn work.
  - The team grows past about 10 members.

## Code repository (owner, 29 November 2026)
- **Code lives in [github.com/ayush-devv/dead_job](https://github.com/ayush-devv/dead_job):** a personal account, public, default branch `main`.
- Commit identity: the GitHub no-reply address `255723864+ayush-devv@users.noreply.github.com`, set **repo-locally**.
- The repo name differs from the project name (SnoozeHire). GitHub can rename a repo later and keeps redirects; that's optional.
- Until a license is added (ADR-0010), public code is "all rights reserved" by default, so others can't legally reuse or contribute to it. Decide the license before inviting contributors.

## Follow-ups
- Server: get the hardware ready (a spare machine or mini PC), install Ubuntu LTS and Tailscale, and add members' devices to the tailnet.
