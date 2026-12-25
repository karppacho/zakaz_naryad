"""Keep Drivematics exports and their odometer values outside the mileage ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0019_drivematics_reports"
down_revision = "0018_order_vehicle_match"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "drivematics_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_name", sa.Text(), nullable=False),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.UniqueConstraint("exported_at", name="uq_drivematics_reports_exported_at"),
        if_not_exists=True,
    )
    op.create_table(
        "drivematics_readings",
        sa.Column(
            "report_id",
            sa.Integer(),
            sa.ForeignKey("drivematics_reports.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("vin", sa.String(17), primary_key=True),
        sa.Column("mileage_km", sa.BigInteger(), nullable=False),
        sa.Column("number", sa.Text()),
        sa.Column("model", sa.Text()),
        sa.Column("measured_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("mileage_km >= 0", name="ck_drivematics_readings_nonnegative_mileage"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_drivematics_readings_vin", "drivematics_readings", ["vin"], if_not_exists=True
    )


def downgrade():
    op.drop_table("drivematics_readings")
    op.drop_table("drivematics_reports")
