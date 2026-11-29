"""durable module state: collector posts, inbox threads, notifications (D4, E4, E6)

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30 18:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import snoozehire.store.types

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this revision."""
    op.create_table(
        "inbox_threads",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("member_id", sa.String(length=128), nullable=False),
        sa.Column("thread_id", sa.String(length=512), nullable=False),
        sa.Column("digest", sa.String(length=256), nullable=False),
        sa.Column("checked_at", snoozehire.store.types.UtcDateTime(timezone=True), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inbox_threads")),
        sa.UniqueConstraint(
            "member_id", "thread_id", name=op.f("uq_inbox_threads_member_id_thread_id")
        ),
    )
    with op.batch_alter_table("inbox_threads", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_inbox_threads_member_id"), ["member_id"], unique=False)

    op.create_table(
        "collector_posts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("member_id", sa.String(length=128), nullable=False),
        sa.Column("post_id", sa.String(length=256), nullable=False),
        sa.Column("opportunity_id", sa.String(length=128), nullable=True),
        sa.Column(
            "last_seen_at", snoozehire.store.types.UtcDateTime(timezone=True), nullable=False
        ),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_collector_posts")),
        sa.UniqueConstraint(
            "member_id", "post_id", name=op.f("uq_collector_posts_member_id_post_id")
        ),
    )
    with op.batch_alter_table("collector_posts", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_collector_posts_member_id"), ["member_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_collector_posts_opportunity_id"), ["opportunity_id"], unique=False
        )

    op.create_table(
        "notification_log",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("member_id", sa.String(length=128), nullable=False),
        sa.Column("channel", sa.String(length=64), nullable=False),
        sa.Column("delivered", sa.Boolean(), nullable=False),
        sa.Column("dismissed", sa.Boolean(), nullable=False),
        sa.Column("dedupe_key", sa.String(length=256), nullable=True),
        sa.Column("at", snoozehire.store.types.UtcDateTime(timezone=True), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification_log")),
    )
    with op.batch_alter_table("notification_log", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_notification_log_member_id"), ["member_id"], unique=False
        )


def downgrade() -> None:
    """Revert this revision."""
    with op.batch_alter_table("notification_log", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_notification_log_member_id"))
    op.drop_table("notification_log")
    with op.batch_alter_table("collector_posts", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_collector_posts_opportunity_id"))
        batch_op.drop_index(batch_op.f("ix_collector_posts_member_id"))
    op.drop_table("collector_posts")
    with op.batch_alter_table("inbox_threads", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_inbox_threads_member_id"))
    op.drop_table("inbox_threads")
