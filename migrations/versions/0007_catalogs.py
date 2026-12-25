"""Store the current work and material catalogues from 1C."""

import sqlalchemy as sa
from alembic import op

revision = "0007_catalogs"
down_revision = "0006_test_order_save"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "one_c_catalogs",
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "one_c_catalog_items",
        sa.Column("kind", sa.String(16), sa.ForeignKey("one_c_catalogs.kind"), primary_key=True),
        sa.Column("local_id", sa.String(100), primary_key=True),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("article", sa.Text(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    for table in ("one_c_catalog_items", "one_c_catalogs"):
        op.drop_table(table)
