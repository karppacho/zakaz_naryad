"""Keep recognized photo sources and the identity that received a write permit."""

import sqlalchemy as sa
from alembic import op

revision = "0026_photo_document_sources"
down_revision = "0025_page_messages"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "draft_photo_sources",
        sa.Column("page_id", sa.String(36), sa.ForeignKey("pages.id"), primary_key=True),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("drafts.id"), nullable=False),
        sa.Column("document_key", sa.String(64)),
        sa.Column("signature", sa.JSON()),
        if_not_exists=True,
    )
    op.create_index("ix_draft_photo_sources_draft_id", "draft_photo_sources", ["draft_id"], if_not_exists=True)
    op.create_index("ix_draft_photo_sources_document_key", "draft_photo_sources", ["document_key"], if_not_exists=True)
    op.create_table(
        "photo_save_identities",
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("fill_jobs.id"), primary_key=True),
        sa.Column("document_key", sa.String(64), nullable=False),
        sa.Column("identity", sa.JSON(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_photo_save_identities_document_key", "photo_save_identities", ["document_key"], if_not_exists=True)


def downgrade():
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS(SELECT 1 FROM draft_photo_sources UNION ALL SELECT 1 FROM photo_save_identities)"
    )):
        raise RuntimeError("Откат удалил бы историю повторных фото и разрешений на запись. Сохраните действующую схему.")
    op.drop_table("photo_save_identities", if_exists=True)
    op.drop_table("draft_photo_sources", if_exists=True)
