"""Store the mileage interval for a model and gearbox combination."""

import sqlalchemy as sa
from alembic import op

revision = "0031_gearbox_service_intervals"
down_revision = "0030_merge_work_and_oil"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("oil_model_standards")}
    if "gearbox_interval_km" not in columns:
        op.add_column(
            "oil_model_standards",
            sa.Column("gearbox_interval_km", sa.Integer, sa.CheckConstraint("gearbox_interval_km > 0")),
        )


def downgrade():
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS(SELECT 1 FROM oil_model_standards WHERE gearbox_interval_km IS NOT NULL)"
    )):
        raise RuntimeError("Откат удалил бы введённые интервалы ТО КПП.")
    op.drop_column("oil_model_standards", "gearbox_interval_km")
