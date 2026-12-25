"""Unify manual and daily Telegram receipts and retain the original daily history."""
import sqlalchemy as sa
from alembic import op

revision = "0022_engine_due_receipts"
down_revision = "0021_stels_binding_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "engine_due_receipts",
        sa.Column("request_key", sa.String(128), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False), sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False), sa.Column("body", sa.Text()),
        sa.Column("attempted_at", sa.DateTime(timezone=True)), sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("message_id", sa.BigInteger()), sa.Column("error", sa.String(100)),
        sa.CheckConstraint("chat_id <> 0", name="ck_engine_receipt_chat"),
        sa.CheckConstraint("kind IN ('daily','manual')", name="ck_engine_receipt_kind"),
        sa.CheckConstraint("state IN ('empty','pending','retry','uncertain','sent','rejected','expired')", name="ck_engine_receipt_state"),
        sa.UniqueConstraint("chat_id", "message_id", name="uq_engine_receipt_message"),
        if_not_exists=True,
    )
    op.create_table(
        "engine_due_receipt_items",
        sa.Column("request_key", sa.String(128), sa.ForeignKey("engine_due_receipts.request_key", ondelete="CASCADE"), primary_key=True),
        sa.Column("vehicle_key", sa.Text(), primary_key=True), sa.Column("service_id", sa.Text(), primary_key=True),
        sa.Column("action", sa.String(8), nullable=False),
        sa.CheckConstraint("action IN ('verify','invite')", name="ck_engine_receipt_action"),
        if_not_exists=True,
    )
    op.create_index("ix_engine_receipt_cycle", "engine_due_receipt_items", ["vehicle_key","service_id"], if_not_exists=True)
    op.execute("""INSERT INTO engine_due_receipts
        (request_key,day,kind,chat_id,state,body,attempted_at,retry_at,message_id,error)
        SELECT 'daily/' || CAST(d.day AS VARCHAR(10)), d.day,'daily',d.chat_id,d.state,d.body,
               d.attempted_at,d.retry_at,d.message_id,d.error FROM engine_due_deliveries d
        WHERE NOT EXISTS (SELECT 1 FROM engine_due_receipts r WHERE r.request_key='daily/' || CAST(d.day AS VARCHAR(10)))""")
    op.execute("""INSERT INTO engine_due_receipt_items (request_key, vehicle_key, service_id, action)
        SELECT 'daily/' || CAST(a.day AS VARCHAR(10)), a.vehicle_key, a.service_id, a.action FROM engine_due_alerts a
        WHERE NOT EXISTS (SELECT 1 FROM engine_due_receipt_items i WHERE i.request_key='daily/' || CAST(a.day AS VARCHAR(10))
            AND i.vehicle_key=a.vehicle_key AND i.service_id=a.service_id)""")


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT COUNT(*) FROM engine_due_receipts WHERE kind='manual'")):
        raise RuntimeError("The previous schema cannot retain manual Telegram receipts.")
    op.execute("DELETE FROM engine_due_alerts")
    op.execute("DELETE FROM engine_due_deliveries")
    op.execute("""INSERT INTO engine_due_deliveries(day,chat_id,state,body,attempted_at,retry_at,message_id,error)
        SELECT day,chat_id,state,body,attempted_at,retry_at,message_id,error FROM engine_due_receipts""")
    op.execute("""INSERT INTO engine_due_alerts(day,vehicle_key,service_id,action)
        SELECT r.day,i.vehicle_key,i.service_id,i.action FROM engine_due_receipts r
        JOIN engine_due_receipt_items i ON i.request_key=r.request_key""")
    op.drop_table("engine_due_receipt_items")
    op.drop_table("engine_due_receipts")
