"""Persist an engine oil choice until the employee confirms its volume."""

import sqlalchemy as sa
from alembic import op

revision = "0029_engine_oil_choice"
down_revision = "0028_streaming_batch_review"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("oil_question_prompts")}
    if "oil_selection" not in columns:
        op.add_column("oil_question_prompts", sa.Column("oil_selection", sa.String(8)))
    if "volume_message_id" not in columns:
        op.add_column("oil_question_prompts", sa.Column("volume_message_id", sa.BigInteger()))
    op.create_index("ix_oil_prompt_volume_reply", "oil_question_prompts", ["owner_id", "volume_message_id"],
                    unique=True, if_not_exists=True)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM oil_question_prompts "
                                   "WHERE oil_selection IS NOT NULL OR volume_message_id IS NOT NULL)")):
        raise RuntimeError("Откат удалил бы действующие вопросы о масле ДВС. Сохраните действующую схему.")
    op.drop_index("ix_oil_prompt_volume_reply", table_name="oil_question_prompts")
    op.drop_column("oil_question_prompts", "volume_message_id")
    op.drop_column("oil_question_prompts", "oil_selection")
