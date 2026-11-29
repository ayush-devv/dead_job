---
name: playbook-greenhouse
description: Apply on Greenhouse job boards (boards.greenhouse.io, job-boards.greenhouse.io, ?gh_jid= links) with the engine's gated browser tools.
---

# Greenhouse

URL shapes: `boards.greenhouse.io/<company>/jobs/<id>`,
`job-boards.greenhouse.io/<company>/jobs/<id>` (also regional hosts such as
`job-boards.eu.greenhouse.io`), or a company page with `?gh_jid=<id>`. Usually **no
account**: one page with the whole form.

## Steps
1. `observe`. If the page says the job is closed or "no longer open", stop and report it.
   Short links from LinkedIn sometimes land on a closed posting.
2. Skip "Autofill with MyGreenhouse" (it needs the member's sign-in).
3. Fill in order: first name, last name, email, phone (a country selector plus number),
   location (city).
4. **Resume:** `act(action="upload", artifact="resume")` on the Resume/CV "Attach"
   control. If the upload is refused or never completes (some networks block the
   upload storage), `park_job(reason="upload_blocked")`; don't try other upload routes.
5. Links: LinkedIn profile, website or GitHub, from saved answers.
6. Custom questions (work authorisation, sponsorship, notice period, salary, "how did you
   hear about us"): `lookup_answer` each; park on any gap.
7. Voluntary self-identification (often US postings): use the member's standing answers
   (default "prefer not to say"); never infer them.
8. Press "Submit application" only with `submit_application`.

## Widgets and quirks
- Location, phone country and many yes/no questions are **type-ahead comboboxes**: `act`
  type the option text, `observe`, then `act` click the matching option. Typed text alone
  doesn't count. For phone country, type the country name and pick the option showing
  the right dialling code; similar names exist.
- An invisible reCAPTCHA is common. If a visible challenge appears:
  `park_job(reason="captcha")`. Never try to solve it.
- Success: "Thank you for applying" or "We received your application", often on a
  `/confirmation` URL.
