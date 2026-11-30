# SnoozeHire

**Get hired while you snooze.** SnoozeHire is an open-source job-search agent for software engineers. It runs on Claude Code. Each person uses their own Claude subscription, either on a laptop or on a small self-hosted team server.

> **Status: pre-release.** The engine, the Claude Code plugin and the team-server deployment are built and tested offline (fake portals, fake mail servers, no real accounts). The live checks (Claude Code member tokens, LinkedIn sign-in, real portal runs, the team pilot) are still to come, so expect rough edges on real sites. See [architecture](docs/architecture.md) and the [portal status matrix](docs/user/portal-status.md).

## Get started
- [Quickstart](docs/user/quickstart.md): install on a laptop as a Claude Code plugin.
- [Configuration reference](docs/user/configuration.md): every setting in the member config file.
- [Safety guide](docs/user/safety.md): caps, the kill switch, what is stored and how to export or delete it. Read this first.
- [Team server guide](docs/user/server.md): install, update and add members on a self-hosted server.
- [Adapter guide](docs/user/adapter-guide.md): add a portal, a job source or a playbook.
- [Threat model](docs/security/threat-model.md)

## What it does
- **Find jobs:** LinkedIn search, hiring posts, job boards and public company job pages. It targets only the cities you choose.
- **Tailor a truthful resume per job:** an ATS-style check with up to 3 improvement rounds and a 90% target. It never invents facts.
- **Apply:** LinkedIn Easy Apply and company career portals (Workday, Greenhouse, Lever and more), including email verification codes.
- **Reach out:** email hiring-post authors who ask for it, but only verified addresses, within daily caps.
- **Track everything:** Gmail and LinkedIn inbox signals, a status for every application, a monitoring sheet, and alerts.

## Safety by design
- Never applies to the same job twice or emails the same person twice.
- Daily caps and a shared LinkedIn activity budget, plus an automatic pause on any account warning.
- No CAPTCHA solving, no bot-detection evasion, no bought or scraped email lists.
- Secrets stay encrypted on your own machine or server. Text from web pages and emails can't trigger sends.

Note: LinkedIn and other sites restrict automation in their terms. You're responsible for how you use this tool with your own accounts.

## Design docs
- [Requirements](docs/requirements.md), locked v1.0 plus a change log
- [Sizing](docs/sizing.md)
- [Architecture](docs/architecture.md) and [decision records](docs/adr/)
- [Implementation plan](docs/implementation-plan.md)

## License
[Apache-2.0](LICENSE) (ADR-0010). Contributions use DCO sign-off (`git commit -s`).
