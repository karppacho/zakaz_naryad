"""Oil standards, vehicle gearbox snapshot and durable replies to oil questions."""
import sqlalchemy as sa
from alembic import op

revision = "0014_service_oils"
down_revision = "0013_fill_status_messages"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "oil_vehicle_cards",
        sa.Column("code", sa.String(100), primary_key=True),
        sa.Column("plate", sa.String(9)),
        sa.Column("registration_certificate", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("gearbox", sa.Text(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_oil_vehicle_cards_plate", "oil_vehicle_cards", ["plate"], if_not_exists=True)
    op.create_table(
        "oil_model_standards",
        sa.Column("model_key", sa.String(240), primary_key=True),
        sa.Column("gearbox", sa.String(100), primary_key=True),
        sa.Column("make", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("engine_oil", sa.Text()),
        sa.Column("engine_litres", sa.String(30)),
        sa.Column("gearbox_oil", sa.Text()),
        sa.Column("gearbox_litres", sa.String(30)),
        if_not_exists=True,
    )
    op.create_table(
        "vehicle_oil_answers",
        sa.Column("vehicle_key", sa.String(120), primary_key=True),
        sa.Column("kind", sa.String(12), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("litres", sa.String(30), nullable=False),
        sa.Column("plate", sa.String(9)),
        sa.Column("vin", sa.String(17)),
        sa.Column("card", sa.String(100)),
        sa.Column("certificate", sa.Text()),
        sa.Column("model_key", sa.String(240)),
        if_not_exists=True,
    )
    for column in ("plate", "vin", "card"):
        op.create_index(f"ix_vehicle_oil_answers_{column}", "vehicle_oil_answers", [column], if_not_exists=True)
    op.create_table(
        "oil_question_prompts",
        sa.Column("owner_id", sa.BigInteger(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), primary_key=True),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("expected_oil", sa.String(64)),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("oil_question_prompts")
    op.drop_table("vehicle_oil_answers")
    op.drop_table("oil_model_standards")
    op.drop_table("oil_vehicle_cards")
