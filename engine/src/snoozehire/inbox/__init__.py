"""LinkedIn inbox reader (E4, E5, E6).

Owned by the outreach module (docs/build/BUILD_BRIEF.md section 4).

* :mod:`.parser`: deterministic extraction of the conversation list, threads and
  LinkedIn notification emails.
* :mod:`.classify`: rule-based DM classification and action items with deadlines.
* :mod:`.store`: ``InboxStore`` (thread states + InboxEvent sink) + in-memory version.
* :mod:`.reader`: ``LinkedInInboxReader.check`` (budget-counted, dedup by thread,
  opportunity linking, alerts) and ``ingest_notification``.
"""
