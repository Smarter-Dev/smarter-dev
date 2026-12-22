"""Private long-term files for the proactive agent."""

import sqlalchemy as sa

from alembic import op

revision = "8cb349f007d2"
down_revision = "98d453bc21ae"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "proactive_files",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("guild_id", sa.String(20), nullable=False),
        sa.Column("path", sa.String(200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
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
        sa.UniqueConstraint("guild_id", "path", name="uq_proactive_file_path"),
        sa.CheckConstraint("length(content) <= 20000", name="ck_proactive_file_size"),
    )


def downgrade() -> None:
    op.drop_table("proactive_files")
