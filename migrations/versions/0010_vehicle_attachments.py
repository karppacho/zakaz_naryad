"""Archive vehicle-card files, their revisions and extracted order lines."""

import sqlalchemy as sa
from alembic import op

revision = "0010_vehicle_attachments"
down_revision = "0009_prepared_fill"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "vehicle_attachment_blobs",
        sa.Column("sha256", sa.String(64), primary_key=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("parse_status", sa.String(15)),
        sa.Column("order_number", sa.Text()),
        sa.Column("order_date", sa.Date()),
        sa.Column("total", sa.Text()),
        sa.Column("detail", sa.Text()),
        if_not_exists=True,
    )
    op.create_table(
        "vehicle_order_attachments",
        sa.Column("vehicle_code", sa.String(100), primary_key=True),
        sa.Column("source_id", sa.String(512), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("sha256", sa.String(64), sa.ForeignKey("vehicle_attachment_blobs.sha256"), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("registration", sa.Text()),
        sa.Column("plate", sa.String(9)),
        sa.Column("media_type", sa.Text()),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )
    for column in ("sha256", "plate"):
        op.create_index(f"ix_vehicle_order_attachments_{column}", "vehicle_order_attachments", [column], if_not_exists=True)
    op.create_table(
        "vehicle_attachment_lines",
        sa.Column("sha256", sa.String(64), sa.ForeignKey("vehicle_attachment_blobs.sha256"), primary_key=True),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Text()),
        sa.Column("unit", sa.Text()),
        sa.Column("price", sa.Text()),
        sa.Column("amount", sa.Text()),
        sa.Column("article", sa.Text()),
        sa.Column("section", sa.Text()),
        sa.Column("search_text", sa.Text(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM vehicle_attachment_blobs)")):
        raise RuntimeError("Архив вложений содержит оригиналы. Сначала сохраните и перенесите архив.")
    op.drop_table("vehicle_attachment_lines")
    op.drop_table("vehicle_order_attachments")
    op.drop_table("vehicle_attachment_blobs")
