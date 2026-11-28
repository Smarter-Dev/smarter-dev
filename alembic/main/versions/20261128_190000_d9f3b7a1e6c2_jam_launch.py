"""jam launch: when a jam's own Discord pieces were made, and its launch message

#515 (2026-11-28). A jam's showcase tags are now made when the jam starts
instead of when it is created. ``jams.launched_at`` is set when that has
worked; ``jams.launch_tried_at`` and ``jams.launch_error`` hold the last try
while it has not. ``jam_messages.kind`` marks a jam's launch message
(``launch``), which waits for ``launched_at``; every existing message is
``scheduled``.

A jam whose start has already passed was set up when it was created, so it is
marked launched at its start and is never launched again. A jam that starts
later launches at its start like a new one: its tags already exist, so that
run finds nothing to make.

The three ``jams`` columns are nullable and ``kind`` has a server default, so
the previous build neither reads nor has to write them.

Revision ID: d9f3b7a1e6c2
Revises: c4e8a2f6d1b9
Create Date: 2026-11-28 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d9f3b7a1e6c2"
down_revision: str | None = "c4e8a2f6d1b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jams", sa.Column("launched_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "jams",
        sa.Column("launch_tried_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("jams", sa.Column("launch_error", sa.Text(), nullable=True))
    op.execute("UPDATE jams SET launched_at = starts_at WHERE starts_at <= now()")
    op.add_column(
        "jam_messages",
        sa.Column(
            "kind", sa.String(length=16), nullable=False, server_default="scheduled"
        ),
    )
    op.create_check_constraint(
        op.f("ck_jam_messages_kind"),
        "jam_messages",
        "kind IN ('scheduled', 'launch')",
    )
    op.create_index(
        "uq_jam_messages_launch",
        "jam_messages",
        ["jam_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'launch'"),
    )


def downgrade() -> None:
    op.drop_index("uq_jam_messages_launch", table_name="jam_messages")
    op.drop_constraint(op.f("ck_jam_messages_kind"), "jam_messages", type_="check")
    op.drop_column("jam_messages", "kind")
    op.drop_column("jams", "launch_error")
    op.drop_column("jams", "launch_tried_at")
    op.drop_column("jams", "launched_at")
