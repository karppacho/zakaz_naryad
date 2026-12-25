"""Keep a time-stamped observation of each accepted tracker identity."""
import sqlalchemy as sa
from alembic import op

revision = "0035_stels_observations"
down_revision = "0034_stels_assignments"
branch_labels = None
depends_on = None

TABLE = "mileage_stels_observations"


def upgrade():
    op.create_table(
        TABLE,
        sa.Column("plate", sa.String(9), primary_key=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("uid", sa.String(128), nullable=False),
        sa.Column("vehicle_code", sa.String(100), nullable=False),
        sa.Column("vin", sa.String(17), nullable=False),
        sa.Column("binding_since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("basis", sa.Text(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM mileage_stels_observations)")):
        raise RuntimeError("Откат удалил бы историю наблюдений СТЕЛС.")
    op.drop_table(TABLE)
