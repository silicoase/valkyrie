import sqlalchemy as sa
from alembic import op

revision: str = "91c4e3a5b702"
down_revision: str = "c194a7e2d610"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '1s'")
    op.add_column("sandbox_cost_cursor", sa.Column("recheck_24h", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sandbox_cost_cursor", sa.Column("recheck_96h", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '1s'")
    op.drop_column("sandbox_cost_cursor", "recheck_96h")
    op.drop_column("sandbox_cost_cursor", "recheck_24h")
