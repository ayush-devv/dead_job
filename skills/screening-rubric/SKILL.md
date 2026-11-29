---
name: screening-rubric
description: How SnoozeHire decides whether a job fits before tailoring (A4, A8, LOC1-LOC7, BF13-BF17). Load when explaining or reviewing screening decisions.
---

# Screening rubric

Screening runs in code before any tailoring, so a poor fit never costs model budget.
Every decision has a machine-readable reason (PR-6). The order:

1. **Already applied / cooldown (A8):** the same company and role within the cooldown
   (default 90 days) or the per-company cap (default 2 active applications) -> skip.
2. **Closed posting (BF1):** a cheap HTTP check before the browser starts -> closed.
3. **Role family (A4):** software engineering only (backend, frontend, full stack,
   mobile, ML, data, infra, security, embedded). Title-exclude words -> skip.
4. **Level and years:** outside the member's levels, or more years required than the
   member's ceiling -> skip.
5. **Stack match (BF15):** weighted share of required skills present in the fact bank;
   below the minimum (default 50%) -> skip.
6. **Work authorisation (BF13):** in order sponsorship -> authorised -> citizenship, per
   country. "No sponsorship" when the member needs it -> skip.
7. **Location (LOC1-LOC7):** names normalised with aliases (Gurugram = Gurgaon,
   Bengaluru = Bangalore, regions expand to their cities); any listed location matching
   is enough; remote follows its own switch; an unknown location parks the job; the JD
   language must be one the member reads.
8. **Pay floor (BF17):** only when the posting states pay; estimates never skip a job.
9. **Blocklist and bad words (BF14):** company blocklist, bad words in the JD (with
   exceptions), clearance required -> skip.

A skip is final for that posting; a park waits for the member.
