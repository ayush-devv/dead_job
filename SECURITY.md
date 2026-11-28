# Security policy

SnoozeHire holds valuable secrets on behalf of its users: Claude Code tokens, Gmail app
passwords, portal passwords and signed-in browser sessions. It also reads untrusted text
(job pages, hiring posts, emails) every day. We take reports seriously (SEC2, SEC3).

## Reporting a vulnerability

**Do not open a public issue.** Report privately through GitHub's private vulnerability
reporting:

- <https://github.com/ayush-devv/dead_job/security/advisories/new>

Please include:

- what an attacker can do (for example: a hostile page triggers a send, a secret reaches a
  log or a model prompt, the submit gate is bypassed, one member reaches another's data);
- the steps or a minimal proof of concept, using the synthetic test persona and the local
  testbed, never real accounts;
- the version or commit you tested.

## What to expect

| Step | Target |
|---|---|
| Acknowledgement | within 5 days |
| First assessment and severity | within 14 days |
| Fix or mitigation for high-severity issues | as fast as possible, usually within 30 days |
| Public advisory and credit (if you want it) | after a fix is released |

## Scope

In scope: the engine (`engine/`), the plugin, the worker and deploy files, the skills and
playbooks, and the documented default configuration. Of special interest:

- prompt injection that leads to a side effect, an off-domain navigation or data exfiltration (S3);
- secrets or OTP codes reaching logs, transcripts or model context (SEC1, B4);
- bypassing the submit gate, idempotency keys, caps or the kill switch (R1, S1, S6, H7);
- cross-member access on a team server (TM2, TM9);
- console or webhook authentication, CSRF and signature checks (SEC4, ADR-0007, ADR-0008).

Out of scope: problems that need root on the server (documented limit in ADR-0007), and
the terms-of-service of third-party sites.

## Supply chain

Dependencies are pinned in `uv.lock`, updated through reviewed pull requests, and container
images are pinned by digest (ADR-0007, ADR-0011). Contributed adapters are reviewed and
cannot reach secrets beyond what their contract grants (SEC3).
