"""Contact finding, Reacher verification, genuineness check, drafts, send_email, follow-ups
and reply handling (O1-O7, S6, BF23, BF24, QA1).

Owned by the outreach module (docs/build/BUILD_BRIEF.md section 4).

* :mod:`.models`: Contact, EmailVerification, OutreachMessage, Suppression.
* :mod:`.store`: ``OutreachStore`` protocol + in-memory implementation.
* :mod:`.addresses`: address extraction, pattern guesses, free-mail/role/disposable.
* :mod:`.reacher`: ``ReacherClient`` (self-hosted Reacher over HTTP), ``DnsMxChecker``
  (live only).
* :mod:`.finder`: ``ContactFinder`` (published address, else verified pattern guess;
  catch-all counts as unverified).
* :mod:`.genuineness`: the O2 check.
* :mod:`.drafting`: the tool-less ``draft_outreach`` step, the truthfulness checks and
  the code-written email frame and follow-up template.
* :mod:`.sender`: ``OutreachSender``, the one gated send path (allowlist, suppression,
  sent log, lock, spacing, policy, retry once).
* :mod:`.tool`: the ``send_email`` MCP tool handler and ``register_tools``.
* :mod:`.pipeline`: ``OutreachPipeline`` for one screened "email me" opportunity.
* :mod:`.followups`: ``FollowUpRunner`` (one follow-up after N days, O5).
* :mod:`.replies`: ``ReplyProcessor`` (classification, opt-out and bounce suppression,
  bounce auto-pause, tracker write-back).
"""
