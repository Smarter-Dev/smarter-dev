"""jam showcase close: when the showcase forum was closed after a jam

#520 (2026-12-01). When the last jam taking entries in a guild passes its
submission deadline, the web app denies @everyone "Create Posts" in the
showcase forum. ``jams.showcase_closed_at`` is set when that has been done for
a jam, so it is done once; ``jams.showcase_close_tried_at`` is the last try, so
a failed one is spaced out.

A jam whose deadline has already passed closed before this existed. It is
marked done at its deadline, so deploying this closes no forum: only a
deadline that passes from now on does.

Both columns are nullable, so the previous build neither reads nor has to
write them.

Revision ID: b6e2c9d4a1f7
Revises: d9f3b7a1e6c2
Create Date: 2026-12-01 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b6e2c9d4a1f7"
down_revision: str | None = "d9f3b7a1e6c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jams",
        sa.Column("showcase_closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "jams",
        sa.Column("showcase_close_tried_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE jams SET showcase_closed_at = submissions_close_at "
        "WHERE submissions_close_at < now()"
    )


def downgrade() -> None:
    op.drop_column("jams", "showcase_close_tried_at")
    op.drop_column("jams", "showcase_closed_at")
