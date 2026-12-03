# Safety guide

SnoozeHire applies to jobs and emails people **in your name, on your own accounts**.
It is built so that the safe thing happens by default; this page says what it does and
what remains your responsibility.

## Responsible use (L1)

This is the notice shown and confirmed on first run:

> Before you continue: SnoozeHire acts on your own accounts.
>
> - You are responsible for complying with the terms of every site it uses for you:
>   LinkedIn, job boards, company career portals, Gmail and WhatsApp.
> - LinkedIn's User Agreement prohibits bots and automated access. Using SnoozeHire with
>   LinkedIn can get your account restricted or banned. The default caps are low, and
>   SnoozeHire pauses itself on any account warning, but the risk is yours.
> - SnoozeHire never solves CAPTCHAs, never evades bot detection and never invents facts
>   about you. Applications and emails are sent in your name: check your settings.
> - Job descriptions, your resume and form contents are sent to Anthropic through your
>   own Claude Code account. Passwords, one-time codes and tokens are never sent to the
>   model.

## What SnoozeHire guarantees in code

| Guarantee | How |
|---|---|
| Never applies to the same job twice, never emails the same person twice (R1) | Deterministic idempotency keys behind database unique constraints; a confirmation check after every browser action |
| Caps hold (S1, S6) | Daily caps per source: one shared LinkedIn action budget across every module, a daily request budget for each JobSpy board and each public ATS API, spacing between emails. LinkedIn-heavy schedules run at night in your time zone by default |
| One command stops everything (H7) | The kill switch, plus automatic pauses on a LinkedIn warning, a bounce spike, a budget stop or repeated adapter failures. Each pause notifies you once, and again every time it comes back after you resume |
| Other people's data is not kept for ever (PV3) | Recruiter contacts, outreach messages and inbox messages are deleted after `privacy.third_party_retention_days` (180 days by default); export and delete commands cover a member's data at any time |
| Truthful resumes and answers (PR-1, QA1) | Tailoring may only reword, reorder and emphasise fact-bank items; a machine check rejects anything else. Built-in portal adapters fill forms only from your saved answers. When the model fills a form, the browser refuses any typed value, chosen option or ticked box that is not your contact details or an answer looked up from your saved answers in that run. Unknown screening questions park the job |
| Secrets stay secret (SEC1) | OS keychain on laptops, envelope encryption on the server. The engine types passwords and codes itself; the model never sees them |
| Hostile pages can't take over (S3) | Model runs have no shell, no file access and no web fetch; navigation and typing are pinned to the job's domains; email goes only to verified contacts |
| No permission bypass (S5) | Claude Code's normal permission system, with documented allowlists |

## What SnoozeHire will never do (non-goals)

- Solve CAPTCHAs or use solver services. A CAPTCHA or bot check means the engine looked
  too fast to the site, so it backs off: the job is set aside, the site rests (6 hours
  after the first check, 24 after the second, `caps.captcha_cooldown_hours`), the job
  is tried again on its own in the visible browser, and the site gets at most one job
  per run while its checks are recent. After the last rest the site's jobs wait in
  Needs attention, where you can solve the check yourself. If you are at the machine
  when a check appears in the visible window, you get an alert and a few minutes to
  solve it there. LinkedIn and Naukri are never retried this way: a check there pauses
  applying until you release it.
- Evade bot detection: no stealth browsers, fingerprint spoofing, proxy rotation,
  user-agent tricks or multiple accounts.
- Scrape profiles in bulk or use bought or scraped email lists.
- Invent or "enhance" experience, skills, metrics or answers.
- Send cold email beyond your caps, or to anyone who asked not to be contacted.

## Your part

- **Keep the caps low**, especially at first. LinkedIn's real limits are not published;
  the defaults are guesses on the safe side.
- **Check your fact bank and standing answers.** Everything SnoozeHire says about you
  comes from them.
- **Sign in yourself.** You sign in to LinkedIn in your own browser profile (on the
  server, through the noVNC view). SnoozeHire never stores your LinkedIn password.
- **Use a Gmail app password**, not your main password, and only on an account with
  2-step verification. Revoke it any time in your Google account.
- **Respect recipients.** When you email people, privacy law where you and they live
  (for example GDPR in the EU, the DPDP Act in India) applies to you. Opt-outs are
  honoured permanently; keep it that way. Keep other people's data only as long as you
  need it: SnoozeHire deletes recruiter contacts, outreach messages and inbox messages
  after `privacy.third_party_retention_days` (180 days by default; lower it if you can),
  once a day while it runs or with `snoozehire store prune`. `snoozehire store export`
  and `snoozehire store delete` answer an access or erasure request for your workspace:
  the export is one zip with every database row and your files (profile, Q&A bank,
  resumes, evidence, settings; passwords by name only), and the delete removes all of
  that plus the browser profile, the run history the engine keeps to resume interrupted
  runs, and every stored secret, in the OS keychain too. Stop everything first
  (`/snoozehire:stop`). On a
  team server your `config.yaml` stays until the admin runs
  `snoozehire server member remove --purge`.
- **Watch what reaches the model.** Job descriptions, your resume, form contents and
  emails that are classified pass through your Claude Code account to Anthropic.
  Passwords, codes and tokens don't. Your job search also passes through whatever
  device, network and Claude account you run it on: avoid managed work devices.

## When something goes wrong

- **A LinkedIn warning or "unusual activity" page:** every module using that account
  pauses itself and you are notified. Don't resume until you have checked your account.
- **An unconfirmed submit (`unknown`):** SnoozeHire never retries blindly. Check the
  portal yourself and mark the job.
- **Anything else:** `/snoozehire:stop` (laptop) or the console's kill switch stops all
  modules at once. Report security issues privately as described in `SECURITY.md`.
