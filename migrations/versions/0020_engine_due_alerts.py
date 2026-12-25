"""Persist one Moscow-day engine service digest and its deduplication history."""

import sqlalchemy as sa
from alembic import op

revision = "0020_engine_due_alerts"
down_revision = "0019_drivematics_reports"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "engine_due_deliveries",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("body", sa.Text()),
        sa.Column("attempted_at", sa.DateTime(timezone=True)),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("message_id", sa.BigInteger()),
        sa.Column("error", sa.String(100)),
        sa.CheckConstraint("chat_id <> 0", name="ck_engine_due_delivery_chat"),
        sa.CheckConstraint(
            "state IN ('empty', 'pending', 'retry', 'uncertain', 'sent', 'rejected', 'expired')",
            name="ck_engine_due_delivery_state",
        ),
        if_not_exists=True,
    )
    op.create_table(
        "engine_due_alerts",
        sa.Column(
            "day",
            sa.Date(),
            sa.ForeignKey("engine_due_deliveries.day", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("vehicle_key", sa.Text(), primary_key=True),
        sa.Column("service_id", sa.Text(), primary_key=True),
        sa.Column("action", sa.String(8), nullable=False),
        sa.CheckConstraint("action IN ('verify', 'invite')", name="ck_engine_due_alert_action"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_engine_due_alerts_cycle",
        "engine_due_alerts",
        ["vehicle_key", "service_id"],
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("engine_due_alerts")
    op.drop_table("engine_due_deliveries")
