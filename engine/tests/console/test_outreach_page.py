"""The read-only outreach page (O3, O4): drafts kept while sending is off, shown so the
member can read them before turning sending on."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta

from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import AutonomyConfig, SnoozeHireConfig
from snoozehire.outreach.models import Contact, ContactSource, MessageStatus, OutreachMessage
from snoozehire.outreach.store import InMemoryOutreachStore
from tests.console.conftest import ASHA, BO, Env, laptop_client, seed, server_client


def _store(env: Env) -> InMemoryOutreachStore:
    store = InMemoryOutreachStore()
    opp = seed(env.store, ASHA.id, "Backend Engineer", "Globex")
    contact = Contact.create(
        member_id=ASHA.id,
        email="priya@globex.example",
        company="Globex",
        source=ContactSource.POST,
        name="Priya Recruiter",
        opportunity_id=opp.id,
    )
    bo_contact = Contact.create(
        member_id=BO.id,
        email="hr@initech.example",
        company="Initech",
        source=ContactSource.POST,
    )
    now = utc_now()

    def message(
        member: str, contact_id: str, key: str, status: MessageStatus, subject: str, body: str
    ) -> OutreachMessage:
        return OutreachMessage(
            member_id=member,
            contact_id=contact_id,
            opportunity_id=opp.id if member == ASHA.id else None,
            campaign="default",
            sequence=0,
            idempotency_key=key,
            message_id=f"<{key}@example.com>",
            to="priya@globex.example" if member == ASHA.id else "hr@initech.example",
            subject=subject,
            body_text=body,
            attachments=["/data/members/asha/resumes/asha-globex.pdf"],
            status=status,
            created_at=now - timedelta(hours=2 if status is MessageStatus.SENT else 1),
            sent_at=now - timedelta(hours=2) if status is MessageStatus.SENT else None,
        )

    async def fill() -> None:
        await store.upsert_contact(contact)
        await store.upsert_contact(bo_contact)
        await store.save_message(
            message(
                ASHA.id,
                contact.id,
                "k-sent",
                MessageStatus.SENT,
                "Earlier note",
                "Sent before.",
            )
        )
        await store.save_message(
            message(
                ASHA.id,
                contact.id,
                "k-draft",
                MessageStatus.DRAFT,
                "Backend role at Globex",
                "Hi Priya,\nI build Python services. <script>alert(1)</script>",
            )
        )
        await store.save_message(
            message(
                BO.id,
                bo_contact.id,
                "k-bo",
                MessageStatus.DRAFT,
                "Bo's private draft",
                "Not Asha's.",
            )
        )

    asyncio.run(fill())
    return store


def _with_sending(env: Env, config: SnoozeHireConfig, on: bool) -> None:
    autonomy = AutonomyConfig.model_validate({**config.autonomy.model_dump(), "outreach_send": on})
    asyncio.run(env.configs.save(config.model_copy(update={"autonomy": autonomy})))


def test_drafts_are_shown_first_with_sending_off(
    env: Env, asha_config: SnoozeHireConfig, laptop_settings: ConsoleSettings
) -> None:
    """Found live: with sending off, drafted emails were stored but nothing showed them."""
    _with_sending(env, asha_config, on=False)
    deps = dataclasses.replace(env.deps, outreach=_store(env))
    page = laptop_client(create_app(deps, laptop_settings)).get("/outreach").text
    assert "Sending is off." in page
    assert "these 1 draft go out on the next outreach run" in page
    assert page.index("Backend role at Globex") < page.index("Earlier note")  # drafts first
    assert "Draft (not sent)" in page
    assert "Priya Recruiter, Globex" in page
    assert "Job: Backend Engineer at Globex" in page
    assert "Attached: asha-globex.pdf" in page  # the file name only, never the path
    assert "/data/members" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page  # model text is escaped
    assert "<script>alert(1)" not in page
    assert "Bo&#39;s private draft" not in page
    assert "Bo's private draft" not in page


def test_sending_on_warns_that_drafts_go_out(
    env: Env, asha_config: SnoozeHireConfig, laptop_settings: ConsoleSettings
) -> None:
    _with_sending(env, asha_config, on=True)
    deps = dataclasses.replace(env.deps, outreach=_store(env))
    page = laptop_client(create_app(deps, laptop_settings)).get("/outreach").text
    assert "Sending is on." in page
    assert "Drafts below go out on the next outreach run." in page


def test_each_member_sees_only_their_own_emails(env: Env, server_settings: ConsoleSettings) -> None:
    deps = dataclasses.replace(env.deps, outreach=_store(env))
    app = create_app(deps, server_settings)
    bo_page = server_client(app, BO.tailscale_login).get("/outreach").text
    assert "Bo&#39;s private draft" in bo_page or "Bo's private draft" in bo_page
    assert "Backend role at Globex" not in bo_page
    assert "priya@globex.example" not in bo_page


def test_without_an_outreach_store_the_page_says_so(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    page = laptop_client(create_app(env.deps, laptop_settings)).get("/outreach").text
    assert "Outreach is not set up on this install." in page
    assert 'href="/outreach"' in page  # in the nav
