"""Retain versioned STELS tracks and non-overlapping binding periods."""

import sqlalchemy as sa
from alembic import op

revision = "0023_stels_track_history"
down_revision = "0022_engine_due_receipts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mileage_stels_binding_periods",
        sa.Column("plate", sa.String(9), primary_key=True),
        sa.Column("valid_from", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("vehicle_code", sa.String(100), nullable=False),
        sa.Column("uid", sa.String(128), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True)),
        sa.Column("basis", sa.Text(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_stels_binding_period_uid", "mileage_stels_binding_periods", ["uid", "valid_from"],
                    if_not_exists=True)
    op.create_table(
        "mileage_stels_track_versions",
        sa.Column("plate", sa.String(32), primary_key=True),
        sa.Column("binding_since", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("uid", sa.String(128), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("km", sa.Float(), nullable=False),
        sa.Column("points", sa.Integer(), nullable=False),
        sa.Column("segment_count", sa.Integer(), nullable=False),
        sa.Column("covered_ms", sa.Integer(), nullable=False),
        sa.Column("first_at", sa.DateTime(timezone=True)),
        sa.Column("last_at", sa.DateTime(timezone=True)),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("usable", sa.Boolean(), nullable=False),
        sa.Column("algorithm", sa.Integer(), nullable=False),
        sa.Column("packed_segments", sa.LargeBinary(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("mileage_stels_track_versions")
    op.drop_table("mileage_stels_binding_periods")
