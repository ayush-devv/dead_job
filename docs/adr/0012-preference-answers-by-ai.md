# ADR-0012: Preference questions answered by the AI; facts still never guessed (amends BF11)

- **Status:** Accepted (4 December 2026; decided by the member, see `docs/build/self-sufficiency-plan.md`)

## Context
Jobs parked as `needs_answer` for questions the member had already answered in other words
("Where did you hear about <Company>?" against a saved "How did you hear about us?", "In
how many days can you join us?" against the notice period). A human added wording variants
to `qa_bank.json` by hand. Other parks were preference questions with no saved answer
(relocation, shifts, expected pay, contract roles). BF11 said: when unsure, park; never guess.

## Decision
1. **Wording.** The Q&A bank compares wordings by a match key that reads "us", "our company"
   and the job's own employer name as one placeholder. The saved key (`question_key`) is
   unchanged. The critical-word guard still applies: a different country, negation, pay kind
   or interval never matches.
2. **Slot mapping.** When `lookup_answer` finds nothing, one cheap, tool-less model step
   (`answer_slot.v1`, `profile/slots.py`) maps the question to one of the member's
   existing answer slots (`qa:<key>`, `standing:<key>`, `field:<name>`). It sees question
   wordings only, never saved answers or contact details. The code accepts only an offered
   slot with no critical-word conflict, reads the value from the member's data and fits it
   to the field. The answer has source `MAPPED`, so it is traced (QA1). The new wording is
   saved as an alias (`alias_of`) that is resolved at lookup time. It follows later changes
   to the profile and needs no model call next time.
3. **Preferences.** If no slot fits and the question asks about a **preference** (willing
   to relocate, shifts or night shifts, travel, hybrid or on-site, contract roles, expected
   pay, whether the notice period is negotiable, how the member heard about the job),
   the model chooses a reasonable answer. Options come from the form; the member's stated
   preferences are the context. The answer has source `AI_CHOSEN` and is traced. It is
   saved to the Q&A bank with `origin: ai_chosen` and `review: true`, so the member can
   correct it. An existing answer is never overwritten (BF10).
4. **Facts are never guessed.** Employers, dates, degrees, grades, years with a skill,
   certifications, licences, work authorisation, visas, citizenship, criminal record,
   EEO data, current or past pay and stock values are never answered this way. A code
   check (`is_factual`) blocks them whatever the model says. They park and are asked once,
   as before.
5. **Fail closed.** A driver error, timeout, invalid output, a slot that was not offered or
   an answer that does not fit the field gives no answer, and the job parks.

## Consequences
- **Good:** fewer `needs_answer` parks. The bank learns aliases itself. Every answer typed
  is still traced to the member's data or to a recorded `lookup_answer` result.
- **Bad:**
  - A preference answer may not be what the member would pick until they review it.
  - One extra cheap model call per missed question. It runs on the engine's driver,
    outside the application's T7 turn budget.
- **BF11 now reads:** park when a **fact** is unknown. Preference questions are answered
  by the AI and flagged for review.
