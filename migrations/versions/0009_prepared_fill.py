"""Keep the operator-approved form with the durable fill job."""

import sqlalchemy as sa
from alembic import op

revision = "0009_prepared_fill"
down_revision = "0008_work_preflight"
branch_labels = None
depends_on = None


def upgrade():
    if "prepared_plan" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("fill_jobs")}:
        op.add_column("fill_jobs", sa.Column("prepared_plan", sa.JSON(), nullable=True))


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM fill_jobs WHERE prepared_plan IS NOT NULL)")):
        raise RuntimeError("Откат удалил бы подтверждённый состав заказов.")
    op.drop_column("fill_jobs", "prepared_plan")
