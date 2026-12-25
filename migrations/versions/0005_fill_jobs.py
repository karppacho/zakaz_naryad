"""Durable queue for unsaved 1C previews and explicit recovery requests."""

import sqlalchemy as sa
from alembic import op

revision = "0005_fill_jobs"
down_revision = "0004_work_decisions"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fill_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id"), nullable=False),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("pending_notice", sa.Boolean(), nullable=False),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("browser_slot", sa.Integer()),
        sa.Column("worker_id", sa.String(64)),
        sa.Column("claim_token", sa.String(36)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("owner_id", "draft_id", "version", name="uq_fill_job_version"),
        sa.UniqueConstraint("browser_slot", name="uq_fill_job_browser"),
        if_not_exists=True,
    )
    op.create_index("ix_fill_jobs_queue", "fill_jobs", ["state", "queued_at", "id"], if_not_exists=True)
    op.create_table(
        "fill_requests",
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id"), primary_key=True),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id"), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("request_id", sa.String(160), primary_key=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("fill_requests")
    op.drop_table("fill_jobs")
