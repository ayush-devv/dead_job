# Contributing to SnoozeHire

Thanks for helping. SnoozeHire applies to jobs with people's real accounts, so the bar for
safety, truthfulness and privacy is higher than for most projects. Please read this page
before opening a pull request.

## Ground rules

1. **Use a personal device and personal accounts (K6, ADR-0002).** Develop on your own
   laptop with your own Claude account, your own GitHub account and a personal commit
   email. Never use an employer's device, account, network or VPN for this project.
2. **No personal data, ever.** Code, fixtures, tests, logs, screenshots and issues must not
   contain real names, emails, phone numbers, salaries, job IDs, or the companies you
   applied to. Use the synthetic persona **Asha Test** (`asha.test@example.com`,
   phone `+1-555-0100`) and fictional companies (`Acme Careers Testbed`, `Example Corp`).
   Scrub saved pages before adding them as fixtures.
3. **Truthful by construction (PR-1, C3).** Tailoring may only reword, reorder and
   emphasise facts from the user's fact bank. Never add code that invents skills, metrics,
   titles, dates or screening answers.
4. **Every side effect goes through the policy layer (R1, H2).** Submits, sends, OTP reads
   and account creation must use idempotency keys, caps and the kill switch, with a test
   that proves it.
5. **Secrets never reach the model, the logs or the repository (SEC1).** Use the vault
   (`SecretStore`) and `fill_credential`; never print or return a secret.
6. **No evasion (non-goals, §5.3 of the requirements).** No CAPTCHA solving, stealth
   browsers, fingerprint spoofing, proxy rotation or scraped contact lists.

## Developer setup

```sh
git clone https://github.com/ayush-devv/dead_job snoozehire && cd snoozehire
git config user.email "<your-github-id>+<your-login>@users.noreply.github.com"
git config user.name "<your-login>"
uv sync
uv run playwright install chromium
uv run snoozehire --version
```

Optional local hooks (the same checks run in CI): `uv run pre-commit install`.

## Checks (all must pass, on macOS, Windows and Linux)

```sh
uv run ruff check .
uv run ruff format --check .
uv run pyright          # strict mode
uv run pytest           # offline; `-m live` runs the opt-in live tests
```

Tests never touch the network except `localhost`, never use real accounts and never call a
real model: use `FakeDriver` from `snoozehire.contracts.driver` and the in-memory fakes in
`engine/tests/contracts/fakes.py`. Live tests are marked `@pytest.mark.live`, gated behind
configuration and skipped by default.

`pytest` runs the tests in parallel, one worker per CPU core (pytest-xdist). Use `-n0` to
run in a single process, for example for `print` debugging or a quick single-file run.
`--pdb` and `-m live` run in a single process on their own, so live tests never hit real
accounts at the same time. A test must not depend on another test or share files outside
`tmp_path`, because tests can run in any order on any worker.

## Code layout and contracts

- `engine/src/snoozehire/contracts/` holds the shared pydantic models and `typing.Protocol`
  interfaces (adapter contract version `CONTRACT_VERSION`, X5). Changing a contract needs a
  maintainer review.
- Portal and source adapters implement `ApplyAdapter` / `SourceAdapter` and ship offline
  fixtures under `engine/tests/fixtures/<module>/` with tests (X4).
- A module adds CLI commands by exposing a `typer.Typer` named `app` in
  `snoozehire/<module>/cli.py`; it is discovered automatically.

## Developer Certificate of Origin (DCO)

Every commit must be signed off (ADR-0010). This certifies the
[Developer Certificate of Origin](https://developercertificate.org/): you wrote the change
or have the right to submit it under the project's Apache-2.0 license.

```sh
git commit -s -m "feat(adapters): add the example portal adapter"
```

The sign-off line must match the commit author. CI rejects pull requests with unsigned
commits. To fix the last commit: `git commit --amend -s --no-edit`.

## Pull requests

- Reference the requirement IDs you implement (for example `B4, BF4`) and any ADR you touch.
- Keep changes focused; add tests with every behaviour change.
- If behaviour deviates from an ADR, update the ADR in the same pull request.
- Only copy code from compatible licenses (MIT, Apache-2.0, BSD) with attribution (L3).

## Reporting problems

- A portal stopped working: open a **Portal broke** issue.
- A portal or job source you want supported: **New portal** / **New source** issues.
- Security problems: see [SECURITY.md](SECURITY.md). Never open a public issue for them.

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).
