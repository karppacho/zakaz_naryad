"""Store worker-confirmed material matches shared by all vehicles."""

import sqlalchemy as sa
from alembic import op

revision = "0003_material_aliases"
down_revision = "0002_fleet_history"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "material_aliases",
        sa.Column("source_article", sa.String(80), primary_key=True),
        sa.Column("catalog_code", sa.Text(), nullable=False),
        sa.Column("catalog_name", sa.Text(), nullable=False),
        sa.Column("catalog_article", sa.Text(), nullable=False),
        sa.Column("revision", sa.String(36), nullable=False),
        sa.Column("confirmed_by", sa.BigInteger(), sa.ForeignKey("users.telegram_id"), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("material_aliases")
