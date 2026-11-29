---
name: playbook-workday
description: Apply on Workday career sites (<company>.wdN.myworkdayjobs.com) with the engine's gated browser tools. Covers accounts, multi-step forms, dropdowns and date fields.
---

# Workday

URL shape: `<company>.wdN.myworkdayjobs.com/<site>/job/...` (N is a number). Each
company's Workday is a separate tenant with its **own account**.

## Accounts and sign-in
- "Apply" offers **Apply Manually**, **Autofill with Resume** or **Use My Last
  Application**. Prefer Autofill with Resume when offered, then correct every field;
  otherwise Apply Manually.
- Many tenants ask to **Create Account** or **Sign In** first. If the member has a saved
  account for this host, use `fill_credential` for email and password. If not, account
  creation happens only when the member turned it on (autonomy switch); otherwise
  `park_job(reason="sign_in_required")`.
- Email verification: `fill_otp` (the engine reads the code; you never see it). No code
  after its two reads: `park_job(reason="needs_code")`.
- A hidden honeypot text field may exist on account pages: leave every field you can't
  see in `observe` empty.
- Some tenants allow guest applications and offer an account only after submit; skip
  that offer.

## Step order (typical, 4-7 steps)
1. **My Information:** "How did you hear about us" (choose the LinkedIn or company
   website option), previously worked here (No unless saved otherwise), country, legal
   name, address, email, phone type (Mobile), country phone code, number.
2. **My Experience:** work history, education, skills, resume upload, websites.
3. **Application Questions:** company-specific; `lookup_answer` each.
4. **Voluntary Disclosures / Self Identify:** standing answers only; the terms checkbox
   is required.
5. **Review**, then submit only with `submit_application`.

## Widgets and gotchas
- Dropdowns are custom buttons with listboxes, not native selects: `act` click the
  button, `observe`, then click the option whose text matches. Option lists from earlier
  dropdowns can stay in the snapshot: pick the option inside the list that just opened.
- Type-ahead fields (source, skills, school, field of study, phone code): type, `observe`,
  click the matching option. After picking one skill the search box may keep its text:
  clear it before typing the next.
- **Pick the country and state first, then type address lines, city and postal code.**
  Choosing the state re-renders the address block and silently wipes earlier text; the
  error only shows at Review ("Specify a valid address").
- Month/year dates are split boxes: type the month, then the year, as separate `act`
  calls.
- Degree lists are tenant-specific: choose the closest truthful option from the fact
  bank's degree; if none fits, `park_job(reason="needs_answer")`. Never pick a wrong
  school or degree just to proceed.
- "Save and Continue" validates the page; read the red error text, fix, continue.
- Unsaved entries are lost if the page reloads.
- Success: a "submitted" or "Congratulations" message, or the candidate home showing the
  application. Some tenants then show an optional follow-up questionnaire: report it as an
  action item; don't fill it unattended.
