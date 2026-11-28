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
