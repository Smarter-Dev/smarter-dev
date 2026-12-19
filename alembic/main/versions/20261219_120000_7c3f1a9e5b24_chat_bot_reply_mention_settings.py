"""AI assistant "replies and mentions only" setting

A member can choose, from ``/privacy``, that the AI assistant reads only their
messages that @mention the bot or reply to one of its messages. The table
holds that choice (``replies_and_mentions_only``) and, for someone who went
back to every message, the moment they did (``all_from``): their ordinary
messages written before it stay hidden. Only the Discord user id, a flag and a
time are stored.

The table is new, so the build before this one never reads it.

Revision ID: 7c3f1a9e5b24
Revises: b6e2c9d4a1f7
Create Date: 2026-12-19 12:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "7c3f1a9e5b24"
down_revision: str | None = "b6e2c9d4a1f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_bot_reply_mention_settings",
        sa.Column("discord_user_id", sa.String(22), nullable=False),
        sa.Column("replies_and_mentions_only", sa.Boolean(), nullable=False),
        sa.Column("all_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "discord_user_id", name=op.f("pk_chat_bot_reply_mention_settings")
        ),
    )


def downgrade() -> None:
    # Dropping the settings would let both runtimes read every message of
    # people who chose replies and mentions only. Refuse while anyone has one.
    settings = op.get_bind().execute(
        sa.text("SELECT count(*) FROM chat_bot_reply_mention_settings")
    ).scalar()
    if settings:
        raise RuntimeError(
            f"Refusing to downgrade: chat_bot_reply_mention_settings has {settings} "
            "row(s). Dropping it exposes messages those people chose to hide."
        )
    op.drop_table("chat_bot_reply_mention_settings")
