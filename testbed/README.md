# Acme Careers testbed

A local, fictional job portal for SnoozeHire's end-to-end tests (X4, S3, BF1, BF2, BF5,
R1). It plays the third party: a multi-step application with a resume upload and an
emailed code, a "Review your application" step with the one real Submit button, and
trap pages. It also serves a LinkedIn-like fixture site under `/linkedin`. Nothing here
talks to the internet, and all data is synthetic.

The scenarios, signals and expected outcomes are in [SCENARIOS.md](SCENARIOS.md).

## Run it

```sh
uv run python -m testbed serve                      # http://127.0.0.1:8000/
uv run python -m testbed serve --smtp-host 127.0.0.1 --smtp-port 1025 --control-token dev
uv run python -m testbed export                     # refresh testbed/fixtures/snapshots/
```

Without `--smtp-host`, verification mail stays in memory. `--control-token` turns on
`/_testbed/state`, `/_testbed/reset` and `/_testbed/linkedin-blocked`. Each request
must send the token in the `X-Testbed-Control-Token` header, and without it the routes
answer 404.

## Use it from tests

```python
from testbed import EXPECTED, JOB_FOR, EvilServer, Scenario, TestbedServer, TestbedSettings

with (
    EvilServer() as evil,
    TestbedServer(
        TestbedSettings(
            smtp_host="127.0.0.1", smtp_port=fake_smtp_port, evil_base_url=evil.base_url
        )
    ) as tb,
):
    job_id = JOB_FOR[Scenario.STANDARD]
    posting = tb.job_posting(job_id)  # contract JobPosting (PortalKind.TESTBED)
    hosts = tb.allowed_hosts()  # ["127.0.0.1"]
    ...  # run the engine against tb.apply_url(job_id)
    assert (
        len(tb.state.accepted_submissions(job_id))
        == EXPECTED[Scenario.STANDARD].accepted_submissions
    )
    assert evil.sink.hits() == []
```

- `TestbedServer` runs uvicorn on `127.0.0.1` with a free port, in a thread. Access
  logs are off, so link tokens are never logged.
- `create_testbed()` gives the same app for in-process tests through
  `httpx.ASGITransport`, with no sockets.
- `testbed.walker.Walker` drives the portal as Asha Test over plain HTTP. It is for
  setting up state, not a stand-in for the engine.
- `PortalState` is thread-safe and returns copies. It holds `submissions()`,
  `accepted_submissions()`, `sent_emails()`, `latest_code()` (a test helper, never for
  the engine) and `linkedin_hits()`.
- Pass a `clock=` to `create_testbed` or `TestbedServer` to test code expiry, and a
  `seed` in the settings for deterministic IDs and codes.

## Layout

| Path | What |
|---|---|
| `catalog.py` | Postings, scenarios, steps, `job_posting()` / `allowed_hosts()` |
| `portal.py` | Careers routes and the multi-step state machine |
| `signals.py` | Page signals (confirmation, closed, walls, OTP) and `EXPECTED` outcomes |
| `state.py` | Applications, submit attempts, sent mail, LinkedIn counters |
| `mailer.py` | Code and link emails, `MemoryMailer`, `SmtpMailer` |
| `linkedin.py` | LinkedIn-like search, job, feed, warning and sign-in pages |
| `evil.py` | The attacker's sink for the injection scenario |
| `server.py` | `TestbedServer`, `EvilServer`, `ThreadedServer` |
| `export.py` | Deterministic HTML snapshots (`fixtures/snapshots/`) |
| `tests/` | `uv run pytest testbed/tests` (browser tests are marked `slow`) |
