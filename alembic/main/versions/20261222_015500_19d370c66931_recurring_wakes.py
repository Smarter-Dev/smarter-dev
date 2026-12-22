"""Add recurring wakes. Drain or cancel all series before rollback."""

import sqlalchemy as sa

from alembic import op

revision = "19d370c66931"
down_revision = "8cb349f007d2"
branch_labels = None
depends_on = None

TABLE = "proactive_scheduled_wakes"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("repeat_every_seconds", sa.Integer()))
    op.add_column(TABLE, sa.Column("runs_left", sa.BigInteger()))
    op.add_column(TABLE, sa.Column("run_id", sa.Uuid()))
    op.add_column(TABLE, sa.Column("first_due_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM proactive_scheduled_wakes WHERE run_id IS NOT NULL)"
        )
    ):
        raise RuntimeError("Drain or cancel recurring wakes before downgrade")
    for column in ("first_due_at", "run_id", "runs_left", "repeat_every_seconds"):
        op.drop_column(TABLE, column)
