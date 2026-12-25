"""Remember the worker's Telegram message for each uploaded page."""

import sqlalchemy as sa
from alembic import op

revision = "0025_page_messages"
down_revision = "0024_stels_identity_cache"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "page_messages",
        sa.Column("page_id", sa.String(36), sa.ForeignKey("pages.id"), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("page_messages", if_exists=True)
