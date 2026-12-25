"""Moscow-day STELS tracks and independently timestamped 1C odometer observations."""

import sqlalchemy as sa
from alembic import op

revision = "0016_daily_mileage"
down_revision = "0015_fill_queue_archive"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mileage_days",
        sa.Column("plate", sa.String(32), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("uid", sa.String(128), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("km", sa.Float(), nullable=False),
        sa.Column("points", sa.Integer(), nullable=False),
        sa.Column("segment_count", sa.Integer(), nullable=False),
        sa.Column("covered_ms", sa.Integer(), nullable=False),
        sa.Column("first_at", sa.DateTime(timezone=True)),
        sa.Column("last_at", sa.DateTime(timezone=True)),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("packed_segments", sa.LargeBinary(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "mileage_readings",
        sa.Column("plate", sa.String(32), primary_key=True),
        sa.Column("event_id", sa.String(128), primary_key=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("gps_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("mileage", sa.Integer(), nullable=False),
        sa.Column("day_only", sa.Boolean(), nullable=False),
        sa.Column("services", sa.JSON(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "mileage_reading_batches",
        sa.Column("plate", sa.String(32), primary_key=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "mileage_vehicles",
        sa.Column("plate", sa.String(9), primary_key=True),
        sa.Column("vehicle_code", sa.String(100)),
        sa.Column("uid", sa.String(128)),
        sa.Column("since", sa.Date(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("reading_km", sa.Integer()),
        sa.Column("reading_at", sa.DateTime(timezone=True)),
        sa.Column("day_only", sa.Boolean(), nullable=False),
        sa.Column("gps_km", sa.Float()),
        sa.Column("as_of", sa.DateTime(timezone=True)),
        sa.Column("through", sa.Date()),
        sa.Column("missing_days", sa.Integer(), nullable=False),
        sa.Column("partial_days", sa.Integer(), nullable=False),
        sa.Column("services", sa.JSON(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "mileage_comparisons",
        sa.Column("plate", sa.String(9), primary_key=True),
        sa.Column("end_id", sa.String(128), primary_key=True),
        sa.Column("start_id", sa.String(128), nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("start_km", sa.Integer(), nullable=False),
        sa.Column("end_km", sa.Integer(), nullable=False),
        sa.Column("gps_km", sa.Float()),
        sa.Column("difference_km", sa.Float()),
        sa.Column("missing_days", sa.Integer(), nullable=False),
        sa.Column("partial_days", sa.Integer(), nullable=False),
        sa.Column("units", sa.JSON(), nullable=False),
        sa.Column("day_only", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("mileage_comparisons")
    op.drop_table("mileage_vehicles")
    op.drop_table("mileage_reading_batches")
    op.drop_table("mileage_readings")
    op.drop_table("mileage_days")
