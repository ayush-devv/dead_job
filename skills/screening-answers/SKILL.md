---
name: screening-answers
description: How apply runs answer application questions - only from saved answers via lookup_answer, with unit conversions, and park when unsure (ON8, BF10-BF13, BF7). Load for apply steps.
---

# Answering application questions

**Every answer comes from `lookup_answer`.** It searches the member's standing answers,
Q&A bank and profile, and converts units. You never write an answer from your own idea of
what is "probably true".

## How
1. Read the question and its options from `observe`. Call `lookup_answer` with the exact
   question text, the field type, the options and whether it is required.
2. `found: true`: use the value. For choice fields, pick the option that matches the
   value's meaning exactly ("Yes, I am authorized to work in ..." matches `true` for an
   authorisation question). Buckets ("0-2 years", "INR 10-20 lakh"): choose the bucket
   containing the saved value.
3. `found: false`, or no option fits: **park** with `park_job(reason="needs_answer",
   question=...)`. The member answers once and it is saved for every future form (ON8).

## Conversions the engine already handles
Lakhs <-> annual amounts, monthly <-> annual pay, notice days <-> weeks or months,
currencies (stated, not live rates), years of experience per skill.

## Always park instead of answering
- National ID numbers, passport or visa numbers, full street address beyond city,
  date of birth when not saved, other people's details (references, relatives).
- Qualifications, certifications, employers or schools not in the fact bank.
- Legal attestations beyond the standard "the information is true" checkbox.
- Anything asking you to pay, install software or upload ID documents (S4).

## Voluntary questions
EEO / diversity questions use the member's standing answers (default "prefer not to
say"). Never infer gender, ethnicity, disability or veteran status.
