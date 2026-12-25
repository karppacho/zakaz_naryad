"""Persist questions that can be delivered while the rest of the batch is recognized."""

import sqlalchemy as sa
from alembic import op

revision = "0028_streaming_batch_review"
down_revision = "0027_batch_deferred_drafts"
branch_labels = None
depends_on = None


def upgrade():
    if "streaming" not in {col["name"] for col in sa.inspect(op.get_bind()).get_columns("batch_delivery")}:
        op.add_column("batch_delivery", sa.Column("streaming", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "batch_review_drafts",
        sa.Column("batch_id", sa.String(36), sa.ForeignKey("batches.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("message_id", sa.BigInteger()),
        if_not_exists=True,
    )
    op.create_table(
        "material_questions",
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id"), nullable=False),
        sa.Column("token", sa.String(34), nullable=False, unique=True),
        sa.Column("source_key", sa.String(80), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("prompt_id", sa.BigInteger()),
        if_not_exists=True,
    )
    op.create_index("ix_material_questions_reply", "material_questions", ["owner_id", "prompt_id"], if_not_exists=True)


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM batch_review_drafts UNION ALL "
                                 "SELECT 1 FROM material_questions)")) or connection.scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM batch_delivery WHERE streaming)")
    ):
        raise RuntimeError("Откат удалил бы очередь вопросов по заказам. Сохраните действующую схему.")
    op.drop_table("batch_review_drafts")
    op.drop_table("material_questions")
    op.drop_column("batch_delivery", "streaming")
