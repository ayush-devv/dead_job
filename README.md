# SnoozeHire

**Get hired while you snooze.** SnoozeHire is an open-source job-search agent for software engineers. It runs on Claude Code. Each person uses their own Claude subscription, either on a laptop or on a small self-hosted team server.

> **Status: architecture final (v1.0), build starting with verification spikes.** There is no code yet. See [architecture](docs/architecture.md).

## What it will do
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
