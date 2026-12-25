"""Store save and readback evidence without rewriting protected attempts."""

import sqlalchemy as sa
from alembic import op

revision = "0033_save_evidence"
down_revision = "0032_current_fleet"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("fill_jobs")}
    if "save_evidence" not in columns:
        op.add_column("fill_jobs", sa.Column("save_evidence", sa.JSON(none_as_null=True)))


def downgrade():
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS(SELECT 1 FROM fill_jobs WHERE save_evidence IS NOT NULL OR state = 'discrepancy')"
    )):
        raise RuntimeError("Откат удалил бы доказательства записи заказ-нарядов.")
    op.drop_column("fill_jobs", "save_evidence")
