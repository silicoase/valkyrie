"""Keep the latest Daytona observation for each sandbox hour.

Revision ID: cc2161d37bd8
Revises: 91c4e3a5b702
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "cc2161d37bd8"
down_revision: str | Sequence[str] | None = "91c4e3a5b702"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "daytona_sandbox_hour",
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("sandbox_id", sa.String(), nullable=False),
        sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
        sa.Column("amount_usd", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("organization_id", "sandbox_id", "hour"),
    )
    op.create_index(
        "ix_daytona_sandbox_hour_updated_at",
        "daytona_sandbox_hour",
        ["updated_at", "organization_id", "sandbox_id", "hour"],
    )

    op.execute("SET LOCAL lock_timeout = '1s'")
    # Keep the column add metadata-only for existing links.
    op.add_column("sandbox", sa.Column("link_xid", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
    op.alter_column("sandbox", "link_xid", server_default=sa.text("txid_current()"))


def downgrade() -> None:
    op.drop_index("ix_daytona_sandbox_hour_updated_at", table_name="daytona_sandbox_hour")
    op.drop_table("daytona_sandbox_hour")
    op.execute("SET LOCAL lock_timeout = '1s'")
    op.drop_column("sandbox", "link_xid")
