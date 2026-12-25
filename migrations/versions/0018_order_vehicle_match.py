"""Store the verified 1C vehicle card and its evidence on an exact repair order."""

import sqlalchemy as sa
from alembic import op

revision = "0018_order_vehicle_match"
down_revision = "0017_order_vin"
branch_labels = None
depends_on = None


def upgrade():
    # A direct bot start can create the current ORM table before Alembic runs.
    columns = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("fleet_orders")}
    if "vehicle_code" not in columns:
        op.add_column("fleet_orders", sa.Column("vehicle_code", sa.String(100), nullable=True))
    if "vehicle_match_evidence" not in columns:
        op.add_column("fleet_orders", sa.Column("vehicle_match_evidence", sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    op.drop_column("fleet_orders", "vehicle_match_evidence")
    op.drop_column("fleet_orders", "vehicle_code")
