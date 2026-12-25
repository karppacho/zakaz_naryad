"""Record current STELS roster membership and confirmed tracker identity."""

import sqlalchemy as sa
from alembic import op

revision = "0021_stels_binding_evidence"
down_revision = "0020_engine_due_alerts"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("mileage_stels_binding_evidence"):
        op.create_table(
            "mileage_stels_binding_evidence",
            sa.Column("plate", sa.String(9), sa.ForeignKey("mileage_vehicles.plate", ondelete="CASCADE"), primary_key=True),
            sa.Column("seen_at", sa.DateTime(timezone=True)),
            sa.Column("verified_at", sa.DateTime(timezone=True)),
            sa.Column("verified_since", sa.DateTime(timezone=True)),
        )
    if not inspector.has_table("mileage_stels_roster"):
        op.create_table(
            "mileage_stels_roster",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("unregistered_uids", sa.JSON(), nullable=False),
        )


def downgrade():
    op.drop_table("mileage_stels_roster")
    op.drop_table("mileage_stels_binding_evidence")
