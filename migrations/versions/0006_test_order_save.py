"""Separate preview requests from irreversible test saves and preserve old receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0006_test_order_save"
down_revision = "0005_fill_jobs"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "test_save_eligible" not in {column["name"] for column in inspector.get_columns("drafts")}:
        op.add_column("drafts", sa.Column("test_save_eligible", sa.Boolean(), nullable=False, server_default=sa.true()))
        op.execute(sa.text("UPDATE drafts SET test_save_eligible = false"))
    # A direct bot start may already have created the current tables via create_all.
    if "mode" not in {column["name"] for column in inspector.get_columns("fill_jobs")}:
        with op.batch_alter_table("fill_jobs") as batch:
            batch.add_column(sa.Column("mode", sa.String(16), server_default="preview", nullable=False))
            batch.add_column(sa.Column("save_key", sa.String(80)))
            batch.add_column(sa.Column("saved_number", sa.String(40)))
            batch.drop_constraint("uq_fill_job_version", type_="unique")
            batch.create_unique_constraint("uq_fill_job_version_mode", ["owner_id", "draft_id", "version", "mode"])
            batch.create_unique_constraint("uq_fill_job_save_key", ["save_key"])
    op.create_index("uq_fill_job_saved_draft", "fill_jobs", ["draft_id"], unique=True, if_not_exists=True,
                    sqlite_where=sa.text("save_key IS NOT NULL"), postgresql_where=sa.text("save_key IS NOT NULL"))
    if "mode" not in {column["name"] for column in inspector.get_columns("fill_requests")}:
        op.add_column("fill_requests", sa.Column("mode", sa.String(16), server_default="preview", nullable=False))


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM fill_jobs WHERE mode <> 'preview' OR save_key IS NOT NULL "
        "OR saved_number IS NOT NULL UNION ALL SELECT 1 FROM fill_requests WHERE mode <> 'preview')"
    )):
        raise RuntimeError("Откат удалил бы историю тестовой записи в 1С. Сохраните действующую схему.")
    op.drop_index("uq_fill_job_saved_draft", table_name="fill_jobs")
    with op.batch_alter_table("fill_jobs") as batch:
        batch.drop_constraint("uq_fill_job_version_mode", type_="unique")
        batch.drop_constraint("uq_fill_job_save_key", type_="unique")
        batch.create_unique_constraint("uq_fill_job_version", ["owner_id", "draft_id", "version"])
        batch.drop_column("saved_number")
        batch.drop_column("save_key")
        batch.drop_column("mode")
    with op.batch_alter_table("fill_requests") as batch:
        batch.drop_column("mode")
    op.drop_column("drafts", "test_save_eligible")
