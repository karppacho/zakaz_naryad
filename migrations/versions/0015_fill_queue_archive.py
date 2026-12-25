"""Archive queue entries by owner and attempt, retaining the original 1C job."""
import sqlalchemy as sa
from alembic import op

revision = "0015_fill_queue_archive"
down_revision = "0014_service_oils"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fill_queue_archive",
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("fill_jobs.id"), primary_key=True),
        sa.Column("attempt", sa.Integer(), primary_key=True),
        sa.Column("prior_state", sa.String(16), nullable=False),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id"), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("fill_queue_archive")
