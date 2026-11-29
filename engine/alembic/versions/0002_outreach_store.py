"""durable outreach store: whole messages and seen replies (O4-O7, R1, S6)

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30 10:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import snoozehire.store.types

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this revision."""
    with op.batch_alter_table("outreach_messages", schema=None) as batch_op:
        batch_op.add_column(sa.Column("data", sa.JSON(), nullable=True))

    op.create_table(
        "outreach_replies_seen",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("member_id", sa.String(length=128), nullable=False),
        sa.Column("message_id", sa.String(length=256), nullable=False),
        sa.Column("seen_at", snoozehire.store.types.UtcDateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outreach_replies_seen")),
        sa.UniqueConstraint(
            "member_id", "message_id", name=op.f("uq_outreach_replies_seen_member_id_message_id")
        ),
    )
    with op.batch_alter_table("outreach_replies_seen", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_outreach_replies_seen_member_id"), ["member_id"], unique=False
        )


def downgrade() -> None:
    """Revert this revision."""
    with op.batch_alter_table("outreach_replies_seen", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_outreach_replies_seen_member_id"))

    op.drop_table("outreach_replies_seen")
    with op.batch_alter_table("outreach_messages", schema=None) as batch_op:
        batch_op.drop_column("data")
