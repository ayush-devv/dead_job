---
name: playbook-naukri
description: Naukri job pages (naukri.com/job-listings-...) are applied to by the engine's own Naukri adapter; a model run there only parks the job.
---

# Naukri

URL shape: `www.naukri.com/job-listings-<title>-<company>-<city>-<years>-<id>`.

**Do not apply here.** On Naukri the "Apply" button sends the application at once and
the recruiter's questions come after it, so the engine applies to Naukri jobs with its
own adapter (paced, counted, one Apply per job). A model run on a Naukri page means
something went wrong before that.

## Steps
1. `observe` the page once.
2. Never press "Apply" or `submit_application` on naukri.com, and never answer the
   question drawer.
3. `park_job(reason="other", detail="a model run reached a Naukri job page")` and
   reply with a one-line summary.

## Quirks
- "Apply on company site" leads to the employer's own page; the engine moves such jobs
  there itself. Do not follow it from here either.
- A CAPTCHA, "unusual activity" or a daily-limit message means
  `park_job(reason="captcha")` or `park_job(reason="account_warning")`; never work
  around it.
