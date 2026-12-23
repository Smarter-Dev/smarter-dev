"""Retire Gemma 4 31B: delete its chat_catalog_models row (#615).

Per the retirement rule in ``model_catalog``, nothing else moves: conversations,
turns and channel pins keep the key they hold, and server-wide settings that
still hold it read through ``RETIRED_SUCCESSORS``.
"""

import sqlalchemy as sa

from alembic import op

revision = "5c1e8f4a9b27"
down_revision = "19d370c66931"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM chat_catalog_models WHERE model_key = :key"
        ).bindparams(key="gemma-4-31b")
    )


def downgrade() -> None:
    # Not restored: ensure_settings re-seeds a row for any key the restored
    # build's catalog carries.
    pass
