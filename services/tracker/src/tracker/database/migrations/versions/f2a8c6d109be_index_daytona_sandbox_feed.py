"""Index the Daytona sandbox feed without blocking sandbox writes.

Revision ID: f2a8c6d109be
Revises: cc2161d37bd8
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2a8c6d109be"
down_revision: str | Sequence[str] | None = "cc2161d37bd8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "ix_sandbox_daytona_link_xid_sandbox_id"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            op.f(_INDEX_NAME),
            "sandbox",
            ["link_xid", "sandbox_id"],
            postgresql_where=sa.text("provider = 'daytona'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(op.f(_INDEX_NAME), table_name="sandbox", postgresql_concurrently=True)
