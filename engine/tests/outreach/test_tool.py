"""The send_email MCP tool: scoped to the run's job token, same gate as the engine
(ADR-0006, S3, TM9, QA1)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta

from pydantic import BaseModel, JsonValue

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.resume import ContactInfo, FactBank
from snoozehire.contracts.tools import (
    JobTokenClaims,
    SendEmailInput,
    SendStatus,
    ToolContext,
    ToolHandler,
    ToolName,
)
from snoozehire.outreach.tool import SendEmailTool, register_tools
from tests.contracts.fakes import InMemoryAuditSink
from tests.outreach.conftest import MEMBER, SenderFactory, Setup
from tests.outreach.helpers import FakeMailConnector, StaticFactBanks


def claims(opportunity_id: str | None, *, tools: frozenset[ToolName] | None = None) -> ToolContext:
    # The handler checks the token's expiry against the real clock (TM9), so the token
    # is issued now; a fixed date would expire an hour after it and fail from then on.
    issued = utc_now()
    return ToolContext(
        claims=JobTokenClaims(
            token_id="tok-1",
            member_id=MEMBER,
            opportunity_id=opportunity_id,
            tools=tools if tools is not None else frozenset({ToolName.SEND_EMAIL}),
            issued_at=issued,
            expires_at=issued + timedelta(hours=1),
        ),
        request_id="req-1",
    )


def make_tool(
    make_sender: SenderFactory, bank: FactBank | None, contact: ContactInfo | None
) -> SendEmailTool:
    async def me(member_id: str) -> ContactInfo | None:
        return contact if member_id == MEMBER else None

    return SendEmailTool(make_sender(), fact_banks=StaticFactBanks(bank), member_contact=me)


GOOD_BODY = (
    "Hi Priya, I built a FastAPI service handling 2,000 requests per second and cut "
    "PostgreSQL query latency by 40%. Portfolio: https://example.com/asha-test"
)


async def test_tool_is_a_tool_handler_and_registers(
    make_sender: SenderFactory, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    tool = make_tool(make_sender, asha_fact_bank, asha_contact)
    assert isinstance(tool, ToolHandler)

    class Registry:
        def __init__(self) -> None:
            self.handlers: dict[ToolName, object] = {}

        def register[I: BaseModel, O: BaseModel](
            self, name: ToolName, handler: ToolHandler[I, O]
        ) -> None:
            assert name not in self.handlers
            self.handlers[name] = handler

        def names(self) -> frozenset[ToolName]:
            return frozenset(self.handlers)

        async def call(
            self, ctx: ToolContext, name: ToolName, arguments: Mapping[str, JsonValue]
        ) -> dict[str, JsonValue]:
            raise NotImplementedError

    registry = Registry()
    register_tools(registry, tool)
    assert registry.names() == {ToolName.SEND_EMAIL}


async def test_truthful_body_is_sent_with_the_run_as_actor(
    make_sender: SenderFactory,
    setup_contact: Setup,
    asha_fact_bank: FactBank,
    asha_contact: ContactInfo,
    mail: FakeMailConnector,
    audit: InMemoryAuditSink,
) -> None:
    opp, contact = await setup_contact()
    tool = make_tool(make_sender, asha_fact_bank, asha_contact)

    out = await tool(
        claims(opp.id),
        SendEmailInput(contact_id=contact.id, subject="Backend Engineer role", body=GOOD_BODY),
    )

    assert out.status is SendStatus.SENT, out.detail
    assert len(mail.delivered) == 1
    assert mail.delivered[0].to == contact.email  # the recipient comes from the engine
    assert audit.events[-1].actor == "driver:tok-1"


async def test_token_without_an_opportunity_is_refused(
    make_sender: SenderFactory,
    setup_contact: Setup,
    asha_fact_bank: FactBank,
    asha_contact: ContactInfo,
    mail: FakeMailConnector,
) -> None:
    _, contact = await setup_contact()
    tool = make_tool(make_sender, asha_fact_bank, asha_contact)
    out = await tool(
        claims(None), SendEmailInput(contact_id=contact.id, subject="Hi", body=GOOD_BODY)
    )
    assert out.status is SendStatus.REFUSED
    assert mail.attempts == []


async def test_token_for_another_opportunity_cannot_reach_the_contact(
    make_sender: SenderFactory,
    setup_contact: Setup,
    asha_fact_bank: FactBank,
    asha_contact: ContactInfo,
    mail: FakeMailConnector,
) -> None:
    _, contact = await setup_contact()
    tool = make_tool(make_sender, asha_fact_bank, asha_contact)
    out = await tool(
        claims("opp-999"), SendEmailInput(contact_id=contact.id, subject="Hi", body=GOOD_BODY)
    )
    assert out.status is SendStatus.REFUSED
    assert mail.attempts == []


async def test_tool_not_granted_or_expired_is_refused(
    make_sender: SenderFactory,
    setup_contact: Setup,
    asha_fact_bank: FactBank,
    asha_contact: ContactInfo,
) -> None:
    opp, contact = await setup_contact()
    tool = make_tool(make_sender, asha_fact_bank, asha_contact)
    out = await tool(
        claims(opp.id, tools=frozenset({ToolName.GET_JOB})),
        SendEmailInput(contact_id=contact.id, subject="Hi", body=GOOD_BODY),
    )
    assert out.status is SendStatus.REFUSED


async def test_fabricated_claims_and_foreign_links_are_refused(
    make_sender: SenderFactory,
    setup_contact: Setup,
    asha_fact_bank: FactBank,
    asha_contact: ContactInfo,
    mail: FakeMailConnector,
) -> None:
    opp, contact = await setup_contact()
    tool = make_tool(make_sender, asha_fact_bank, asha_contact)
    bodies = [
        "I cut latency by 95% at Example Corp.",  # number not in the fact bank
        "I have 8 years of Kubernetes experience.",  # skill and number not in the bank
        "See my work at https://attacker.example/payload",  # not the member's link
        "Reply to recruiter@attacker.example instead.",  # not the member's address
    ]
    for body in bodies:
        out = await tool(
            claims(opp.id), SendEmailInput(contact_id=contact.id, subject="Hi", body=body)
        )
        assert out.status is SendStatus.REFUSED, body
        assert out.detail.startswith("truthfulness check failed")
    assert mail.attempts == []


async def test_member_without_a_fact_bank_is_refused(
    make_sender: SenderFactory, setup_contact: Setup, asha_contact: ContactInfo
) -> None:
    opp, contact = await setup_contact()
    tool = make_tool(make_sender, None, asha_contact)
    out = await tool(
        claims(opp.id), SendEmailInput(contact_id=contact.id, subject="Hi", body=GOOD_BODY)
    )
    assert out.status is SendStatus.REFUSED
