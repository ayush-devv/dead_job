# Self-sufficient apply engine: plan

Status: approved by the member 2026-12-04 (all four builds; preference questions: "let AI decide"). Goal: fewer parked jobs, and an engine that learns from every
run, without breaking QA1 ("zero fabricated facts") or BF11 ("never guess").

## Where parks come from (one live night, 71 parked)

| Group | Share | Who fixes it |
|---|---|---|
| Engine faults (selector_broken, stuck, low_confidence, unknown_portal, upload) | ~50% | the engine |
| Questions the engine could not map to a saved answer | ~12% | the engine (most), the member once (rest) |
| Dead postings (404, expired) | ~11% | the engine: close, never park |
| CAPTCHA, bot walls, sign-ins, passwords | ~25% | the member (by design: S-rules) |

## What exists today

- Site lessons after each tier-2 run (`spine/lessons.py`), fed back as hints; almost all
  come from parks (now: clean submits are reviewed too, confirmed lessons ranked first).
- Proposals for adapters/playbooks (`browser/learning.py`): written, never reviewed (93).
- `spine/revive.py` unparks needs_answer jobs the provider can now answer.
- Only STUCK escalates (BF6); only CAPTCHA/bot_wall sites come back after a cool-down.
- The tier-2 model is text-only (no screenshots).

## Plan, ranked by jobs unblocked

1. **Question to slot mapping.** The model maps a new screening question to an existing
   answer slot from a fixed list (notice period, source/heard-via, degree completed, total
   years, current CTC, RSU value, relocation, ...). The value still comes from the member's
   data, so every answer stays traced (QA1). A question that fits no slot is asked once and
   becomes a new slot. Replaces hand-added wording variants in the Q&A bank; employer names
   are normalised out ("Where did you hear about <Company>?").
2. **Auto-retry engine faults on a new engine version.** selector_broken, stuck,
   low_confidence and adapter failures are retried once whenever the installed engine
   changes (a new version is a change, so BF6 holds). No manual re-queue.
3. **Dead postings close themselves.** A 404 / "job expired" / "no longer exists" page
   closes the job instead of parking it.
4. **Screenshot tool for the tier-2 model.** `observe_screenshot` returns a downscaled image of the
   viewport; used for date pickers, custom buttons and widgets the accessibility tree hides.
5. **More derived answers from the fact bank.** Degree completed, graduation year, years
   of experience options (fix the range matcher), each with the fact it came from.
6. **Learn from successes.** Record lessons after clean submits too (keep the best 8 per
   site); show the proposals in the console with one-click accept (X6: never applied
   silently).
7. **Human-only work as one daily list.** CAPTCHA, sign-ins and email checks are batched
   into one "5-minute to-do" notification instead of scattered parks.

## Needs the member's decision

- **Default answers for preference questions** (e.g. "willing to relocate", "open to
  shifts", "expected CTC") from a declared policy instead of parking. This changes BF11 and
  needs the member's go-ahead. **Decided 2026-12-04: AI chooses preference answers,
  facts are never guessed ([ADR-0012](../adr/0012-preference-answers-by-ai.md)).**

## Stays human

CAPTCHA and bot-wall solving, passwords and one-time codes typed by the member (security
rules S-series and the member's standing instructions).
