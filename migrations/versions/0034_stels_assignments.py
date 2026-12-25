"""Store independently dated STELS assignments without changing existing periods."""

import sqlalchemy as sa
from alembic import op

revision = "0034_stels_assignments"
down_revision = "0033_save_evidence"
branch_labels = None
depends_on = None

TABLE = "mileage_stels_assignments"


def upgrade():
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plate", sa.String(9), nullable=False),
        sa.Column("uid", sa.String(128), nullable=False),
        sa.Column("vehicle_code", sa.String(100), nullable=False),
        sa.Column("vin", sa.String(17), nullable=False),
        sa.Column("start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("start < \"end\"", name="ck_stels_assignment_interval"),
        sa.CheckConstraint("recorded_at >= \"end\"", name="ck_stels_assignment_recorded"),
        sa.CheckConstraint("revoked_at >= recorded_at", name="ck_stels_assignment_revoked"),
        if_not_exists=True,
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM mileage_stels_assignments)")):
        raise RuntimeError("Откат удалил бы историю подтверждений установки СТЕЛС.")
    op.drop_table(TABLE)
