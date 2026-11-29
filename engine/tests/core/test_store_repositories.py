"""Member-scoped repositories, export and delete (TM2, E1, C10, ON11, BF4, BF10, E3-E5,
O4, O6, PV4, PV6, H5)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from snoozehire.contracts.config import MemberInfo, MemberRole, SnoozeHireConfig
from snoozehire.contracts.connectors import (
    ActionItem,
    ActionItemKind,
    InboxChannel,
    InboxEvent,
    MessageClass,
    PortalAccount,
)
from snoozehire.contracts.errors import IdempotencyConflict, MemberScopeViolation, NotFound
from snoozehire.contracts.jobs import JobPosting
from snoozehire.contracts.resume import (
    FabricationCheck,
    FactBank,
    FactBankProvider,
    IterationRecord,
    LoopStopReason,
    OutputFormat,
    Profile,
    Provenance,
    QaEntry,
    ResumeArtifact,
    ScoreReport,
    TailoredResume,
)
from snoozehire.contracts.tools import EvidenceKind, EvidenceRef
from snoozehire.store import Store, delete_member_data, export_member_data
from snoozehire.store.db import Database
from snoozehire.vault import EncryptedSecretStore, KeyEncryptionKey, portal_password

SHA = "a" * 64


@pytest.fixture
def store(db: Database) -> Store:
    return Store(db)


async def test_store_open_migrates(sqlite_path: Path) -> None:
    store = await Store.open(f"sqlite:///{sqlite_path.as_posix()}")
    try:
        assert await store.members.list() == []
    finally:
        await store.close()


async def test_members(store: Store) -> None:
    await store.members.save(
        MemberInfo(id="asha", display_name="Asha Test", tailscale_login="asha@example.com")
    )
    await store.members.save(MemberInfo(id="bob", display_name="Bob", role=MemberRole.ADMIN))
    found = await store.members.by_login("asha@example.com")
    assert found is not None
    assert found.id == "asha"
    await store.members.set_active("bob", False)
    assert [m.id for m in await store.members.list(active_only=True)] == ["asha"]
    with pytest.raises(NotFound):
        await store.members.set_active("carol", True)


async def test_scope_rejects_bad_member_ids(store: Store) -> None:
    with pytest.raises(ValidationError):
        store.for_member("../etc")


async def test_settings_snapshot(store: Store, asha_config: SnoozeHireConfig) -> None:
    scope = store.for_member("asha")
    assert await scope.settings.load() is None
    await scope.settings.save(asha_config)
    assert await scope.settings.load() == asha_config
    with pytest.raises(MemberScopeViolation):
        await store.for_member("bob").settings.save(asha_config)


async def test_fact_bank_versions(store: Store, asha_fact_bank: FactBank) -> None:
    repo = store.fact_banks
    assert isinstance(repo, FactBankProvider)
    assert await repo.latest("asha") is None
    first = await repo.save(asha_fact_bank)
    second = await repo.save(asha_fact_bank.model_copy(update={"items": asha_fact_bank.items[:2]}))
    assert (first.version, second.version) == (1, 2)
    latest = await repo.latest("asha")
    assert latest is not None
    assert len(latest.items) == 2
    old = await repo.get("asha", 1)
    assert old is not None
    assert old.ids == asha_fact_bank.ids
    assert await repo.latest("bob") is None


async def test_profile_versions(store: Store, asha_profile: Profile) -> None:
    repo = store.for_member("asha").profiles
    await repo.save(asha_profile)
    saved = await repo.save(asha_profile.model_copy(update={"notice_period_days": 60}))
    assert saved.version == 2
    latest = await repo.latest()
    assert latest is not None
    assert latest.notice_period_days == 60
    with pytest.raises(MemberScopeViolation):
        await store.for_member("bob").profiles.save(asha_profile)


async def test_qa_bank_country_fallback_and_export(store: Store) -> None:
    qa = store.for_member("asha").qa
    await qa.upsert(QaEntry(key="notice_period", question="Notice period?", answer="30 days"))
    await qa.upsert(
        QaEntry(key="notice_period", question="Notice period?", answer="2 weeks", country="US")
    )
    us = await qa.get("notice_period", "us")
    assert us is not None
    assert us.answer == "2 weeks"
    fallback = await qa.get("notice_period", "IN")
    assert fallback is not None
    assert fallback.answer == "30 days"
    await qa.mark_used("notice_period")
    exported = await qa.export()
    assert [(e.country, e.times_used) for e in exported] == [(None, 1), ("US", 0)]
    bob = store.for_member("bob").qa
    assert await bob.import_entries(exported) == 2
    assert await store.for_member("carol").qa.get("notice_period") is None


async def test_contacts_suppressions_and_outreach(store: Store) -> None:
    scope = store.for_member("asha")
    contact_id = await scope.contacts.upsert("HR@Example.com", name="Recruiter", allowlisted=True)
    again = await scope.contacts.upsert("hr@example.com", verification="valid")
    assert again == contact_id
    contact = await scope.contacts.get(contact_id)
    assert contact is not None
    assert (contact["email"], contact["verification"]) == ("hr@example.com", "valid")
    assert await store.for_member("bob").contacts.get(contact_id) is None
    with pytest.raises(ValueError, match="email"):
        await scope.contacts.upsert("not-an-email")
    await scope.suppressions.add("optout.example.org", "replied stop")
    await scope.suppressions.add("optout.example.org")
    assert await scope.suppressions.is_suppressed("Jo@OptOut.example.org")
    assert not await store.for_member("bob").suppressions.is_suppressed("jo@optout.example.org")
    outreach = scope.outreach
    await outreach.record(
        message_id="<m1@example.com>", idempotency_key="k1", campaign="c", status="sent"
    )
    with pytest.raises(IdempotencyConflict):  # same Message-ID, different key
        await outreach.record(
            message_id="<m1@example.com>", idempotency_key="k2", campaign="c", status="sent"
        )
    with pytest.raises(IdempotencyConflict):  # same key, different Message-ID
        await outreach.record(
            message_id="<m2@example.com>", idempotency_key="k1", campaign="c", status="sent"
        )
    await scope.outreach.mark("<m1@example.com>", status="bounced")
    assert await scope.outreach.status("<m1@example.com>") == "bounced"


async def test_portal_accounts_point_into_the_vault(
    store: Store, db: Database, tmp_path: Path
) -> None:
    """BF4: host -> account, the password only in the vault."""
    scope = store.for_member("asha")
    ref = portal_password("asha", "careers.example.com")
    vault = EncryptedSecretStore(db, KeyEncryptionKey.create(tmp_path / "kek.key"))
    await vault.put(ref, SecretStr("generated-Pa55"))
    account = PortalAccount(
        member_id="asha",
        host="Careers.Example.com",
        email="asha.test@example.com",
        password_ref=ref,
    )
    await scope.portal_accounts.save(account)
    loaded = await scope.portal_accounts.get("careers.example.com")
    assert loaded is not None
    assert loaded.password_ref == ref
    assert (await vault.get(loaded.password_ref)).get_secret_value() == "generated-Pa55"
    assert await store.for_member("bob").portal_accounts.get("careers.example.com") is None
    with pytest.raises(MemberScopeViolation):
        await store.for_member("bob").portal_accounts.save(account)
    await scope.portal_accounts.delete("careers.example.com")
    assert await scope.portal_accounts.get("careers.example.com") is None


async def test_inbox_dedup_and_action_items(store: Store) -> None:
    inbox = store.for_member("asha").inbox
    due = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)
    event = InboxEvent(
        member_id="asha",
        channel=InboxChannel.EMAIL,
        external_id="<assessment-1@example.com>",
        sender="talent@example.com",
        subject="Coding assessment",
        received_at=datetime(2026, 11, 30, 9, 0, tzinfo=UTC),
        classification=MessageClass.ASSESSMENT,
        action_items=[
            ActionItem(kind=ActionItemKind.CODING_ASSESSMENT, title="Take the test", deadline=due)
        ],
    )
    stored, created = await inbox.add(event)
    assert created
    assert stored.id is not None
    again, created_again = await inbox.add(event)
    assert not created_again
    assert again.id == stored.id
    items = await inbox.open_action_items()
    assert [i.title for _, i in items] == ["Take the test"]
    await inbox.mark_done(items[0][0])
    assert await inbox.open_action_items() == []
    with pytest.raises(NotFound):
        await store.for_member("bob").inbox.mark_done(items[0][0])
    with pytest.raises(MemberScopeViolation):
        await store.for_member("bob").inbox.add(event)


def _iteration(n: int, total: float) -> IterationRecord:
    return IterationRecord.model_validate(
        {
            "iteration": n,
            "resume": TailoredResume.model_validate(
                {"member_id": "asha", "fact_bank_version": 1, "iteration": n, "sections": []}
            ),
            "ats": ScoreReport(total=total),
            "fabrication": FabricationCheck(passed=True),
            "combined_score": total,
        }
    )


async def test_applications_iterations_and_provenance(
    store: Store, member_id: str, sample_posting: JobPosting
) -> None:
    opp = (await store.opportunities.upsert_posting(member_id, sample_posting)).opportunity
    apps = store.for_member(member_id).applications
    app_id = await apps.ensure(opp.id, idempotency_key="submit_application:asha:x")
    assert await apps.ensure(opp.id) == app_id
    await apps.record_iteration(app_id, _iteration(1, 82.0))
    await apps.record_iteration(app_id, _iteration(2, 91.0))
    assert [it.ats.total for it in await apps.iterations(app_id)] == [82.0, 91.0]
    artifact = ResumeArtifact(
        path="resumes/a.pdf", sha256=SHA, format=OutputFormat.PDF, page_count=1
    )
    provenance = Provenance(
        member_id=member_id,
        opportunity_id=opp.id,
        fact_bank_version=1,
        jd_sha256=SHA,
        iterations=await apps.iterations(app_id),
        chosen_iteration=2,
        stop_reason=LoopStopReason.TARGET_REACHED,
        artifact=artifact,
    )
    await apps.set_provenance(app_id, provenance)
    await apps.mark_submitted(app_id, answers={"notice_period": "30 days"})
    stored = await apps.provenance(app_id)
    assert stored is not None
    assert stored.chosen_iteration == 2
    with pytest.raises(NotFound):
        await store.for_member("bob").applications.provenance(app_id)


async def test_evidence_and_retention(store: Store) -> None:
    evidence = store.for_member("asha").evidence
    now = datetime(2026, 11, 30, tzinfo=UTC)
    shot = EvidenceRef(kind=EvidenceKind.CONFIRMATION, path="evidence/c.webp", sha256=SHA)
    trace = EvidenceRef(kind=EvidenceKind.STEP_TRACE, path="evidence/t.json", sha256=SHA)
    await evidence.add(shot, opportunity_id=None)
    trace_id = await evidence.add(trace, expires_at=now + timedelta(days=30))
    assert await evidence.expired(now) == []
    assert await evidence.expired(now + timedelta(days=31)) == [(trace_id, "evidence/t.json")]
    await evidence.forget([trace_id])
    assert await evidence.expired(now + timedelta(days=31)) == []


async def test_run_logs(store: Store) -> None:
    runs = store.for_member("asha").runs
    run_id = await runs.start("apply")
    await runs.finish(run_id, status="ok", summary={"applied": 3}, usage={"turns": 40})
    recent = await runs.recent()
    assert recent[0]["summary"] == {"applied": 3}
    with pytest.raises(NotFound):
        await store.for_member("bob").runs.finish(run_id, status="ok")


async def test_export_and_delete_one_member(
    store: Store, db: Database, tmp_path: Path, sample_posting: JobPosting
) -> None:
    """PV4: one command exports a member's data, one deletes it; others are untouched."""
    vault = EncryptedSecretStore(db, KeyEncryptionKey.create(tmp_path / "kek.key"))
    for member in ("asha", "bob"):
        await store.opportunities.upsert_posting(member, sample_posting)
        await store.for_member(member).suppressions.add("x@example.com")
        await vault.put(portal_password(member, "example.com"), SecretStr("p"))
    exported = await export_member_data(db, "asha")
    assert len(exported["opportunities"]) == 1
    assert exported["secret_names"] == [{"name": "portal/example.com/password"}]
    assert "secrets" not in exported
    counts = await delete_member_data(db, "asha")
    assert counts["opportunities"] == 1
    assert counts["secrets"] == 1
    assert await store.opportunities.list_for_member("asha") == []
    assert len(await store.opportunities.list_for_member("bob")) == 1
    assert await vault.names("bob") == ["portal/example.com/password"]
