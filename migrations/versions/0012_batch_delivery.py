"""Remember the current Telegram card for a multi-document batch."""
import sqlalchemy as sa
from alembic import op

revision = "0012_batch_delivery"
down_revision = "0011_performed_total"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "batch_delivery",
        sa.Column("batch_id", sa.String(36), sa.ForeignKey("batches.id"), primary_key=True),
        sa.Column("shown_draft_id", sa.String(36), sa.ForeignKey("drafts.id")),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("batch_delivery")
