## What and why

<!-- What does this change do? Which requirement IDs (e.g. B4, BF4) and ADRs does it touch? -->

## Checklist

- [ ] Every commit is signed off (`git commit -s`, DCO).
- [ ] `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright` and `uv run pytest` pass.
- [ ] New side effects go through the policy layer (idempotency key, caps, kill switch), with a test.
- [ ] No secrets reach logs, prompts or return values.
- [ ] No personal data in code, fixtures, tests or screenshots (synthetic persona "Asha Test" only).
- [ ] Docs and ADRs updated if behaviour changed.
