---
name: playbook-lever
description: Apply on Lever job pages (jobs.lever.co) with the engine's gated browser tools.
---

# Lever

URL shape: `jobs.lever.co/<company>/<posting-id>`, with an "Apply for this job" button
that opens `/apply`. **No account**: one page.

## Steps
1. `observe` the posting; follow "Apply for this job" with `act`.
2. **Resume first:** `act(action="upload", artifact="resume")` on the resume field. Lever
   parses it and pre-fills name, email, phone, current company and sometimes location.
3. **Check every pre-filled field** against saved answers and fix it. The parser can put
   resume header text (for example a relocation note) into "Current location": always
   re-type location from the saved answer.
4. Links (LinkedIn, GitHub, portfolio) from saved answers.
5. Custom question cards (radio, text, native select): `lookup_answer` each; park on any
   gap. Leave "Additional information" empty unless a saved answer provides text.
6. EEO survey (US postings): standing answers only (default "prefer not to say").
7. Press the visible "Submit application" button only with `submit_application`.

## Quirks
- A hidden invisible-hCaptcha button can sit next to the real submit control; always use
  the visible one from `observe`. A visible challenge: `park_job(reason="captcha")`.
- Success URL ends in `/thanks` with "Application submitted!".
