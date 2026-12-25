"""Keep the vehicle VIN with its repair order independently of PDF retention."""

import sqlalchemy as sa
from alembic import op

revision = "0017_order_vin"
down_revision = "0016_daily_mileage"
branch_labels = None
depends_on = None


def upgrade():
    # Direct local starts can create the current ORM schema before Alembic runs.
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("fleet_orders")}
    if "vin" not in columns:
        op.add_column("fleet_orders", sa.Column("vin", sa.String(17), nullable=True))
    if "vin_conflict" not in columns:
        op.add_column("fleet_orders", sa.Column("vin_conflict", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_fleet_orders_vin", "fleet_orders", ["vin"], if_not_exists=True)


def downgrade():
    op.drop_index("ix_fleet_orders_vin", table_name="fleet_orders")
    op.drop_column("fleet_orders", "vin_conflict")
    op.drop_column("fleet_orders", "vin")
