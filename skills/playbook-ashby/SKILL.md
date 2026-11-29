---
name: playbook-ashby
description: Apply on Ashby job pages (jobs.ashbyhq.com) with the engine's gated browser tools.
---

# Ashby

URL shape: `jobs.ashbyhq.com/<company>/<id>/application`. **No account**: one page with
name, email, resume, custom questions and "Submit Application".

## Steps
1. `observe` the application page.
2. Name, email, phone and links from saved answers.
3. **Resume:** `act(action="upload", artifact="resume")`. Ashby uploads the file straight
   to cloud storage; some networks block that. If the upload shows "failed to upload" or
   never finishes, `park_job(reason="upload_blocked")`. There is no paste-text fallback.
4. Custom questions: yes/no questions are button pairs; radio options have generated ids;
   free text boxes save as you type. `lookup_answer` each; park on any gap.
5. Date pickers are calendar widgets (month/day/year): open with `act` click, move to the
   month, click the day; check the shown value in `observe`.
6. Submit only with `submit_application`.

## Quirks
- An invisible reCAPTCHA runs on submit; a visible challenge means
  `park_job(reason="captcha")`.
- A stuck "We're updating your application" message after submit means the upload never
  completed: report `unknown` and park, never resubmit.
