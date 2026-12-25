"""Keep the model's answers for work wordings, one request per wording."""

import sqlalchemy as sa
from alembic import op

revision = "0027_work_suggestions"
down_revision = "0026_photo_document_sources"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "work_suggestions",
        sa.Column("cache_key", sa.String(64), primary_key=True),
        sa.Column("meaning_key", sa.String(64), nullable=False),
        sa.Column("catalog_sha", sa.String(64), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("code", sa.Text(), nullable=True),
        sa.Column("confidence", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_work_suggestions_meaning_key", "work_suggestions", ["meaning_key"], if_not_exists=True)


def downgrade():
    # The table is only a cache of paid answers: nothing else depends on it, so it can be dropped
    # (the answers are asked again when needed).
    op.drop_index("ix_work_suggestions_meaning_key", table_name="work_suggestions", if_exists=True)
    op.drop_table("work_suggestions", if_exists=True)
