"""LinkedIn hiring-post collector, post classifier and routing (D1-D5, QA2, S1, S7).

Owned by the outreach module (docs/build/BUILD_BRIEF.md section 4).

* :mod:`.linkedin`: ``PageSource`` (fixture, HTTP for the testbed, live CDP behind a
  flag), ``BudgetedLinkedIn`` (shared LinkedIn action budget, pacing, host pinning,
  account-health detection and auto-pause), ``detect_account_health``.
* :mod:`.posts`: deterministic parsing of post search/feed pages and profile cards.
* :mod:`.rules`: hiring cues, calls to action and scam flags (D5).
* :mod:`.classifier`: the tool-less ``classify_post`` step and the rules+model
  ``assess`` gate (QA2).
* :mod:`.routing`: link -> apply, "email me" -> outreach, "DM me"/comment -> park,
  scam -> skipped, via ``OpportunityStore.upsert_posting`` (X8).
* :mod:`.store`: the D4 post log (``PostStore`` protocol + in-memory implementation).
* :mod:`.collector`: ``PostCollector.scan`` (one budgeted scan) and
  ``queries_from_config``.
"""
