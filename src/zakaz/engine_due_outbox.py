"""Persistent daily delivery and the maintenance actions it contains."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from zakaz.storage import Base


class EngineDueDeliveryRow(Base):
    __tablename__ = "engine_due_deliveries"
    __table_args__ = (
        CheckConstraint("chat_id <> 0", name="ck_engine_due_delivery_chat"),
        CheckConstraint(
            "state IN ('empty', 'pending', 'retry', 'uncertain', 'sent', 'rejected', 'expired')",
            name="ck_engine_due_delivery_state",
        ),
    )

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16))
    body: Mapped[str | None] = mapped_column(Text)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(String(100))


class EngineDueAlertRow(Base):
    __tablename__ = "engine_due_alerts"
    __table_args__ = (
        CheckConstraint("action IN ('verify', 'invite')", name="ck_engine_due_alert_action"),
        Index("ix_engine_due_alerts_cycle", "vehicle_key", "service_id"),
    )

    day: Mapped[date] = mapped_column(
        Date, ForeignKey("engine_due_deliveries.day", ondelete="CASCADE"), primary_key=True
    )
    vehicle_key: Mapped[str] = mapped_column(Text, primary_key=True)
    service_id: Mapped[str] = mapped_column(Text, primary_key=True)
    action: Mapped[str] = mapped_column(String(8))


class EngineDueReceiptRow(Base):
    """One scheduled or explicitly requested dispatch, including its Telegram outcome."""

    __tablename__ = "engine_due_receipts"
    __table_args__ = (
        CheckConstraint("chat_id <> 0", name="ck_engine_receipt_chat"),
        CheckConstraint("kind IN ('daily', 'manual')", name="ck_engine_receipt_kind"),
        CheckConstraint(
            "state IN ('empty','pending','retry','uncertain','sent','rejected','expired')",
            name="ck_engine_receipt_state",
        ),
        UniqueConstraint("chat_id", "message_id", name="uq_engine_receipt_message"),
    )

    request_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    day: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(8))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16))
    body: Mapped[str | None] = mapped_column(Text)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(String(100))


class EngineDueReceiptItemRow(Base):
    __tablename__ = "engine_due_receipt_items"
    __table_args__ = (
        CheckConstraint("action IN ('verify','invite')", name="ck_engine_receipt_action"),
        Index("ix_engine_receipt_cycle", "vehicle_key", "service_id"),
    )

    request_key: Mapped[str] = mapped_column(
        ForeignKey("engine_due_receipts.request_key", ondelete="CASCADE"), primary_key=True
    )
    vehicle_key: Mapped[str] = mapped_column(Text, primary_key=True)
    service_id: Mapped[str] = mapped_column(Text, primary_key=True)
    action: Mapped[str] = mapped_column(String(8))
