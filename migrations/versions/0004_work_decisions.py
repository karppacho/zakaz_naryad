"""Remember a worker's work and billing decisions for one original page."""

import sqlalchemy as sa
from alembic import op

revision = "0004_work_decisions"
down_revision = "0003_material_aliases"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "work_decisions",
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id"), primary_key=True),
        sa.Column("page_sha256", sa.String(64), primary_key=True),
        sa.Column("work_sha256", sa.String(64), primary_key=True),
        sa.Column("canonical_name", sa.Text(), nullable=True),
        sa.Column("included", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.String(36), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("work_decisions")
