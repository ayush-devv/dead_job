---
name: playbook-linkedin
description: Apply through LinkedIn Easy Apply with the engine's gated browser tools. Load for apply runs whose portal is linkedin.
---

# LinkedIn Easy Apply

URL shape: `linkedin.com/jobs/view/<id>` with an **Easy Apply** button. Every LinkedIn
page action counts against the member's daily LinkedIn budget (S1): be economical, never
reload or re-open pages "to check".

## Before you start
1. `get_job` tells you the apply URL, the pinned hosts and whether this is a dry run.
2. `observe` the job page. If you see a sign-in wall, "unusual activity", a security
   check, a restriction notice or any re-verification page: **stop** and
   `park_job(reason="account_warning")`. The engine checks the page itself and pauses
   every LinkedIn module when it confirms the warning; never try to get around it (S7).
3. If the page says the job is no longer accepting applications, `park_job` is not
   needed: report it and stop (the engine marks it closed).

## The modal
The Easy Apply form is a multi-step modal (usually Contact info, Resume, Additional
questions, Review). It is a top-layer dialog: always work from a fresh `observe` after
each `act`, because refs change between steps.

1. **Contact info:** email and phone are pre-filled from the profile. Choose the email
   and phone country from the member's saved answers (`lookup_answer`); never type a
   value that isn't in them.
2. **Resume:** `act(action="upload", artifact="resume")` on the upload control. Older
   uploads appear as a radio list; only select one if `get_job` says this job's tailored
   resume is the one already uploaded (normally upload the new one).
3. **Additional questions:** for every question, `lookup_answer`. Numeric boxes (years,
   salary, notice) need plain numbers; the saved answers include unit conversions.
   Radio groups often have empty labels: read the group's question text and the option
   order from `observe`. No answer, or an answer you are unsure about:
   `park_job(reason="needs_answer", question=...)`. Never guess.
4. **Review:** untick "Follow <company>" unless the member's saved answers say otherwise.
   The final button ("Submit application") is a submit control: press it **only** with
   `submit_application`. `act` will refuse it.

## Gotchas
- "Next" and "Review" are safe with `act`; if a step turns out to submit, the engine's
  confirmation backstop records it and the job is never submitted twice.
- Validation errors appear inline in red under the field; `observe`, fix, continue.
- After submit, success shows "Application submitted" or "Your application was sent".
  Anything else is reported as `unknown`, never retried blindly.
- Never send Enter in a text field and never message the poster from this flow.
