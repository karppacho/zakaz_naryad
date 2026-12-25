"""Append-only XLSX odometer snapshots from Drivematics."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    insert,
    select,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

if TYPE_CHECKING:
    from zakaz.drivematics_xlsx import DrivematicsRow


class DrivematicsBase(DeclarativeBase):
    """The odometer destination is migrated independently of the bot's startup DB."""


class DrivematicsReportRow(DrivematicsBase):
    __tablename__ = "drivematics_reports"
    __table_args__ = (UniqueConstraint("exported_at", name="uq_drivematics_reports_exported_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_name: Mapped[str] = mapped_column(Text)
    exported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content_sha256: Mapped[str] = mapped_column(String(64))


class DrivematicsReadingRow(DrivematicsBase):
    __tablename__ = "drivematics_readings"
    __table_args__ = (
        CheckConstraint("mileage_km >= 0", name="ck_drivematics_readings_nonnegative_mileage"),
    )

    report_id: Mapped[int] = mapped_column(
        ForeignKey("drivematics_reports.id", ondelete="CASCADE"), primary_key=True
    )
    vin: Mapped[str] = mapped_column(String(17), primary_key=True, index=True)
    mileage_km: Mapped[int] = mapped_column(BigInteger)
    number: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    measured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


async def save_report(
    sessions: async_sessionmaker[AsyncSession],
    *,
    source_name: str,
    exported_at: datetime,
    content_sha256: str,
    rows: tuple[DrivematicsRow, ...],
) -> bool:
    """Store the report and readings together, or return False for the same export."""
    if exported_at.utcoffset() is None:
        raise ValueError("Укажите время выгрузки Драйвматики с часовым поясом")
    exported_at = exported_at.astimezone(UTC)
    content_sha256 = content_sha256.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", content_sha256):
        raise ValueError("Некорректная контрольная сумма SHA-256 отчёта Драйвматики")
    if not rows:
        raise ValueError("В отчёте Драйвматики нет показаний одометра")

    async with sessions.begin() as session:
        dialect = session.get_bind().dialect.name
        if dialect == "sqlite":
            report_insert = sqlite_insert(DrivematicsReportRow)
        elif dialect == "postgresql":
            report_insert = pg_insert(DrivematicsReportRow)
        else:
            raise ValueError(f"Неподдерживаемая СУБД для отчёта Драйвматики: {dialect}")
        report_id = await session.scalar(
            report_insert.values(
                source_name=source_name, exported_at=exported_at, content_sha256=content_sha256
            )
            .on_conflict_do_nothing(index_elements=[DrivematicsReportRow.exported_at])
            .returning(DrivematicsReportRow.id)
        )
        if report_id is None:
            existing_sha256 = await session.scalar(
                select(DrivematicsReportRow.content_sha256).where(
                    DrivematicsReportRow.exported_at == exported_at
                )
            )
            if existing_sha256 != content_sha256:
                raise ValueError(
                    "На это время уже сохранён отчёт Драйвматики с другой контрольной суммой"
                )
            return False

        await session.execute(
            insert(DrivematicsReadingRow.__table__),
            [
                {
                    "report_id": report_id,
                    "vin": row.vin,
                    "mileage_km": row.mileage_km,
                    "number": row.number,
                    "model": row.model,
                }
                for row in rows
            ],
        )
    return True
