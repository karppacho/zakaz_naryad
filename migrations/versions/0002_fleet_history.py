"""Cache the 1C vehicle catalogue, confirmed histories and native order PDFs."""

import sqlalchemy as sa
from alembic import op

revision = "0002_fleet_history"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fleet_vehicles",
        sa.Column("code", sa.String(100), primary_key=True),
        sa.Column("registration", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("plate", sa.String(9)),
        if_not_exists=True,
    )
    op.create_index("ix_fleet_vehicles_plate", "fleet_vehicles", ["plate"], if_not_exists=True)
    op.create_table(
        "vehicle_histories",
        sa.Column("plate", sa.String(9), primary_key=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "fleet_orders",
        sa.Column("plate", sa.String(9), sa.ForeignKey("vehicle_histories.plate"), primary_key=True),
        sa.Column("number", sa.String(40), primary_key=True),
        sa.Column("order_date", sa.String(28), primary_key=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("snapshot", sa.JSON(none_as_null=True)),
        sa.Column("pdf", sa.LargeBinary()),
        sa.Column("document_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        if_not_exists=True,
    )
    op.create_index("ix_fleet_orders_expires_at", "fleet_orders", ["expires_at"], if_not_exists=True)


def downgrade():
    op.drop_table("fleet_orders")
    op.drop_table("vehicle_histories")
    op.drop_table("fleet_vehicles")
    op.execute("DELETE FROM service_meta WHERE key IN "
               "('fleet.catalogue_at', 'fleet.last_sync_day', 'fleet.scheduled_from', "
               "'fleet.order_register_at', 'fleet.order_register_attempt_at', 'fleet.order_register_incomplete') "
               "OR key LIKE 'fleet.partial!_history!_at.%' ESCAPE '!'")
