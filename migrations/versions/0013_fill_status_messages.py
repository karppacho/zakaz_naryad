"""Link Telegram submission receipts to their queue jobs."""
import sqlalchemy as sa
from alembic import op

revision = "0013_fill_status_messages"
down_revision = "0012_batch_delivery"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fill_status_messages",
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("fill_jobs.id"), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("owner_id", "message_id"),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("fill_status_messages")
