"""Keep per-order work choices, contextual suggestions and pending searches."""

import sqlalchemy as sa
from alembic import op

revision = "0008_work_preflight"
down_revision = "0007_catalogs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "draft_work_choices",
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.Integer, primary_key=True),
        sa.Column("line_index", sa.Integer, primary_key=True),
        sa.Column("catalog_sha", sa.String(64), nullable=False),
        sa.Column("catalog_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("code", sa.Text, nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "work_name_suggestions",
        sa.Column("context_key", sa.String(64), primary_key=True),
        sa.Column("target_key", sa.String(64), primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("code", sa.Text, nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "work_search_prompts",
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("owner_id", sa.BigInteger, sa.ForeignKey("users.telegram_id"), nullable=False),
        sa.Column("message_id", sa.BigInteger, nullable=False),
        sa.Column("token", sa.String(64), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("work_search_prompts")
    op.drop_table("work_name_suggestions")
    op.drop_table("draft_work_choices")
