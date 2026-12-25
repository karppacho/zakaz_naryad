"""Remember orders deferred by the worker after their delivery cursor has moved."""

import sqlalchemy as sa
from alembic import op

revision = "0027_batch_deferred_drafts"
down_revision = "0026_photo_document_sources"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "batch_deferred_drafts",
        sa.Column("batch_id", sa.String(36), sa.ForeignKey("batches.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), primary_key=True),
        sa.Column("callback_data", sa.String(64), primary_key=True),
        if_not_exists=True,
    )
    op.create_index("ix_batch_deferred_draft_button", "batch_deferred_drafts",
                    ["draft_id", "message_id", "callback_data"], if_not_exists=True)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM batch_deferred_drafts)")):
        raise RuntimeError("Откат удалил бы отметки об отложенных заказах. Сохраните действующую схему.")
    op.drop_table("batch_deferred_drafts")
