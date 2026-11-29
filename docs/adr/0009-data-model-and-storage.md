# ADR-0009: Data model and storage

- **Status:** Accepted (29 November 2026; delegated by the owner)

## Context
The requirements involved: E1 (one record per opportunity), X8 (identity across sources), R1/H2 (idempotency), C10 (resume provenance), ON11 (versioned profile), IN4 (migrations), PV3/PV4/PV6 (retention, export, delete), TM2 (per-member isolation).

Sizing: the database grows under 100 MB a year. Evidence is about 3 GB per member per year with PV6. The engine is the **only writer** (ADR-0003).

## Decision
1. **SQLite everywhere by default:** one database file per installation in WAL mode, used by DBOS and the app tables. Backups are a nightly online backup, optionally with Litestream.
   - **Postgres is a supported option** through the same SQLAlchemy and DBOS URL, for teams above about 10 members or if lock contention shows up.
   - CI runs SQLite on every push and Postgres nightly.
2. **Access:**
   - SQLAlchemy 2 with **Alembic migrations**. Updates take a backup before migrating (IN4).
   - Every table carries `member_id`. A repository layer scopes every query to the calling member or job token (TM2).
3. **Core entities:**
   - **Member, MemberSettings**, and a versioned **Profile / FactBankItem / StandingAnswer** (ON11, BF10).
   - **ResumeTrack**.
   - **JobPosting** (normalised; many sources) → **Opportunity**: lifecycle state (E2) and identity keys, i.e. company + normalised title + requisition ID or source job IDs (X8).
   - **Application:**
     - idempotency key (unique), fact-bank version and resume artifact (hash and path, C10);
     - a **ScoreIteration** for each loop round;
     - evidence references (BF3).
   - **Contact** (verification status) and **OutreachMessage** (deterministic Message-ID, unique), plus a **Suppression** list (opt-outs).
   - **InboxEvent** (email and LinkedIn DM), deduplicated by Message-ID or thread ID, and **ActionItem** (with deadlines).
   - **BudgetCounter**: per member, per source, per day (S1, S6, T7).
   - **PortalAccount**, pointing to a secret reference.
   - **Secret**: ciphertext only (ADR-0007).
   - **Adapter / ProposedAdapter** (X6, X7). **RunLog** and **AuditLog**.
4. **Files:** evidence, resumes and JDs go in per-member directories on that member's volume, referenced by hash. Retention follows PV6. `export` and `delete` work per member (PV4).

## Consequences
- **Good:** no database server on a laptop or a small team server; one file to back up; unique constraints make exactly-once enforceable in the database itself.
- **Bad:**
  - Supporting two databases adds the nightly Postgres CI job.
  - SQLite with DBOS in production is unproven (spike check 1).
- **Revisit when:**
  - The spike shows DBOS + SQLite problems. Then use Postgres on the server and keep SQLite for laptops.
  - The team grows past about 10 members.

## Build notes (multi-agent build, integration on 29 November 2026)

- **Migrations.**
  - The Alembic version table is `snoozehire_alembic_version`, because DBOS shares the database file, and autogenerate ignores non-SnoozeHire tables.
  - Migrations live in `engine/alembic` and now ship in the wheel as `snoozehire/store/_alembic` (hatch force-include).
  - The Postgres paths (asyncpg, now the `snoozehire[postgres]` extra) are coded but run only in the nightly Postgres CI.
- **Shared adapter status.** `adapter_status` (the Adapter entity) is shared across members (`member_id` NULL). A failure report never moves degraded back to ok.
- **A8 company cap.** It is a counter window that resets after `reapply_cooldown_days`; screening remains the primary A8 check.
- **Resume stores are file-backed.** Profile, fact bank and Q&A bank are versioned JSON files under `<data_dir>/members/<id>/` (atomic writes, file lock), behind the `ProfileProvider` / `FactBankProvider` protocols, instead of SQL tables. The resume artifacts, the JD snapshots and the provenance records (`FileProvenanceStore`) also live there. `OpportunityStore.record_preparation` links the chosen resume (score, SHA-256, fact-bank version) to the opportunity row (C10).
- **Store additions (integration).**
  - `record_signal` sets `last_signal_at` and `next_action` (E7, BF23).
  - `transition(..., at=)` back-dates imported history (ON10).
- **Deferred change requests, still open:**
  - durable SQL tables for outreach's contacts, messages and suppressions, the collector's post log, the inbox events (one shared `InboxEventStore` protocol now exists in contracts) and the notification log;
  - `IdentityKey.platform_ids`;
  - an `upsert_posting` merge policy that fills empty JD fields and keeps EMAIL routes and poster extras;
  - `Opportunity.last_signal`.

  Until then outreach runs on `InMemoryOutreachStore`. R1 for email still holds through the policy key and the connector's sent log.
