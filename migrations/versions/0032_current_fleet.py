"""Keep verified current vehicles separate from the historical directory."""

import sqlalchemy as sa
from alembic import op

revision = "0032_current_fleet"
down_revision = "0031_gearbox_service_intervals"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("current_fleet_vehicles"):
        return  # A direct bot start can already have created tables from ORM metadata.
    op.create_table(
        "current_fleet_vehicles",
        sa.Column("code", sa.String(100), primary_key=True),
        sa.Column("registration", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("plate", sa.String(9)),
        sa.Column("registration_certificate", sa.String(10)),
    )
    op.create_index("ix_current_fleet_vehicles_plate", "current_fleet_vehicles", ["plate"])


def downgrade():
    op.execute("DELETE FROM service_meta WHERE key = 'fleet.current_catalogue_at'")
    op.drop_index("ix_current_fleet_vehicles_plate", table_name="current_fleet_vehicles")
    op.drop_table("current_fleet_vehicles")
