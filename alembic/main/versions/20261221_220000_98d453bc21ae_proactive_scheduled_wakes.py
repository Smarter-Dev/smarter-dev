"""Durable one-shot guild wakes. Deploy before the proactive worker."""

import sqlalchemy as sa

from alembic import op

revision = "98d453bc21ae"
down_revision = "7c3f1a9e5b24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "proactive_scheduled_wakes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("guild_id", sa.String(20)),
        sa.Column("channel_id", sa.String(20)),
        sa.Column("note", sa.String(500)),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_until", sa.DateTime(timezone=True)),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.String(32)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_proactive_scheduled_wakes_due_at", "proactive_scheduled_wakes", ["due_at"]
    )
    op.create_index(
        "ix_proactive_scheduled_wakes_guild_id",
        "proactive_scheduled_wakes",
        ["guild_id"],
    )


def downgrade() -> None:
    op.drop_table("proactive_scheduled_wakes")
