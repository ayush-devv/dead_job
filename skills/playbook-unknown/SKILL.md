---
name: playbook-unknown
description: Apply on a career portal without its own playbook (iCIMS, SmartRecruiters, Taleo, Workable, custom company sites...) using the generic tier-2 flow, and record what a new playbook needs.
---

# Unknown portal

Use for any portal without a `playbook-<portal>` skill. You have a tight turn budget
(T7): work methodically and park early rather than wander.

## Procedure
1. `get_job`, then `observe`. Identify the vendor from the URL, page title or footer
   ("Powered by ..."). Note it in your final report.
2. **Before typing anything,** list every field on the page from `observe` and decide its
   answer with `lookup_answer`. Any required field with no saved answer:
   `park_job(reason="needs_answer", question=...)`.
3. Sign-in, account creation, 2FA, a CAPTCHA or a bot wall: park with the matching
   reason (`sign_in_required`, `two_factor`, `captcha`, `bot_wall`). Account creation
   only if the member's autonomy switch allows it.
4. Sensitive required fields (national ID numbers, full street address beyond city,
   other people's details, qualifications or employers not in the fact bank):
   `park_job(reason="sensitive_field")`.
5. Upload the resume with `act(action="upload", artifact="resume")`; a blocked upload is
   `park_job(reason="upload_blocked")`.
6. Move page by page with `act` on "Next"/"Continue"; `observe` after each.
7. The final submit control is refused by `act`: press it only with
   `submit_application`, after the review page.
8. If two actions in a row change nothing, stop: `park_job(reason="stuck")`.

## Known hard cases
- Some application pages load their form in a way the browser can't render (blank page,
  script blocked). Park with `selector_broken`; don't retry.
- Fields inside embedded frames or shadow DOM still appear in `observe` when reachable;
  if they don't, park.
- Upload-to-cloud-storage portals can be blocked by the network: park, don't loop.

## What to report for a new playbook (X6)
At the end, summarise for the proposal: URL patterns, whether an account was needed, the
step order and field names, widget types (custom dropdowns, type-aheads, date formats,
upload method), success text or URL, and any gotcha. Never include the member's answers,
contact details or IDs in that summary.
