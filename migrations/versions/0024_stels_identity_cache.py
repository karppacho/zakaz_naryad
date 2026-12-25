"""Keep confirmed STELS identity evidence and its recheck schedule."""

import sqlalchemy as sa
from alembic import op

revision = "0024_stels_identity_cache"
down_revision = "0023_stels_track_history"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mileage_stels_identity_cache",
        sa.Column("plate", sa.String(9), primary_key=True),
        sa.Column("uid", sa.String(128), primary_key=True),
        sa.Column("vehicle_code", sa.String(100), primary_key=True),
        sa.Column("vin", sa.String(17), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("first_confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("check_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paused_at", sa.DateTime(timezone=True)),
        sa.Column("pause_reason", sa.Text()),
        if_not_exists=True,
    )
    op.create_table(
        "mileage_stels_identity_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("registry_fingerprint", sa.String(64), nullable=False),
        sa.Column("candidate_fingerprint", sa.String(64), nullable=False),
        sa.Column("last_full_check_at", sa.DateTime(timezone=True)),
        sa.Column("check_due_at", sa.DateTime(timezone=True)),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("mileage_stels_identity_run")
    op.drop_table("mileage_stels_identity_cache")
