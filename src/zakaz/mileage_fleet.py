"""Current odometer estimate and comparisons with the next confirmed 1C reading."""
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    inspect,
)
from sqlalchemy.orm import Mapped, mapped_column

from zakaz.storage import Base


class MileageVehicle(Base):
    __tablename__ = "mileage_vehicles"

    plate: Mapped[str] = mapped_column(String(9), primary_key=True)
    vehicle_code: Mapped[str | None] = mapped_column(String(100))
    uid: Mapped[str | None] = mapped_column(String(128))
    since: Mapped[date] = mapped_column(Date)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32))
    detail: Mapped[str] = mapped_column(Text, default="")
    reading_km: Mapped[int | None] = mapped_column(Integer)
    reading_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    day_only: Mapped[bool] = mapped_column(Boolean, default=False)
    gps_km: Mapped[float | None] = mapped_column(Float)
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    through: Mapped[date | None] = mapped_column(Date)
    missing_days: Mapped[int] = mapped_column(Integer, default=0)
    partial_days: Mapped[int] = mapped_column(Integer, default=0)
    services: Mapped[dict] = mapped_column(JSON, default=dict)


class StelsBindingEvidence(Base):
    __tablename__ = "mileage_stels_binding_evidence"

    plate: Mapped[str] = mapped_column(ForeignKey("mileage_vehicles.plate", ondelete="CASCADE"), primary_key=True)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StelsRosterRun(Base):
    __tablename__ = "mileage_stels_roster"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    unregistered_uids: Mapped[list[str]] = mapped_column(JSON)


class StelsBindingPeriod(Base):
    __tablename__ = "mileage_stels_binding_periods"
    __table_args__ = (Index("ix_stels_binding_period_uid", "uid", "valid_from"),)

    plate: Mapped[str] = mapped_column(String(9), primary_key=True)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    vehicle_code: Mapped[str] = mapped_column(String(100))
    uid: Mapped[str] = mapped_column(String(128))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    basis: Mapped[str] = mapped_column(Text)


class StelsIdentityCache(Base):
    __tablename__ = "mileage_stels_identity_cache"

    plate: Mapped[str] = mapped_column(String(9), primary_key=True)
    uid: Mapped[str] = mapped_column(String(128), primary_key=True)
    vehicle_code: Mapped[str] = mapped_column(String(100), primary_key=True)
    vin: Mapped[str] = mapped_column(String(17))
    source: Mapped[str] = mapped_column(String(32))
    fingerprint: Mapped[str] = mapped_column(String(64))
    first_confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    check_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pause_reason: Mapped[str | None] = mapped_column(Text)


class StelsIdentityRun(Base):
    __tablename__ = "mileage_stels_identity_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    registry_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    candidate_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    last_full_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


ROSTER_BASIS = "Поля актуального реестра СТЕЛС"
AUTO_IDENTITY_BASIS = "Автоматическое сопоставление СТЕЛС и 1С по госномеру и VIN"
SUFFIX_BASIS = "СТЕЛС: проверены трекер, госномер и окончание VIN по трём базам 1С"
FULL_VIN_BASIS = "СТЕЛС: проверены трекер, госномер и полный VIN"
AUTOMATIC_BASES = frozenset((ROSTER_BASIS, AUTO_IDENTITY_BASIS, SUFFIX_BASIS, FULL_VIN_BASIS))
ROSTER_MAX_AGE = timedelta(hours=26)
GPS_BINDING_ISSUE = "Требуется сверка связи госномера с трекером СТЕЛС."


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def current_gps_start(vehicle, evidence, roster, now):
    if (vehicle is None or evidence is None or roster is None or not vehicle.uid or not vehicle.vehicle_code
            or vehicle.status in {"binding_review", "pending"} or evidence.verified_since is None
            or evidence.verified_at is None or evidence.seen_at is None):
        return None
    checked = _utc(vehicle.checked_at)
    start = _utc(evidence.verified_since)
    if (start <= checked <= now and now - checked <= ROSTER_MAX_AGE
            and checked == _utc(roster.checked_at) == _utc(evidence.verified_at) == _utc(evidence.seen_at)):
        return start
    return None


def _has_stels_roster_tables(conn):
    inspector = inspect(conn)
    return all(inspector.has_table(table.__tablename__) for table in (StelsBindingEvidence, StelsRosterRun))


async def has_stels_binding_evidence(session):
    connection = await session.connection()
    return await connection.run_sync(_has_stels_roster_tables)


async def has_stels_track_history(session):
    connection = await session.connection()
    return await connection.run_sync(lambda conn: inspect(conn).has_table(StelsBindingPeriod.__tablename__))


class MileageComparison(Base):
    __tablename__ = "mileage_comparisons"

    plate: Mapped[str] = mapped_column(String(9), primary_key=True)
    end_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    start_id: Mapped[str] = mapped_column(String(128))
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    start_km: Mapped[int] = mapped_column(Integer)
    end_km: Mapped[int] = mapped_column(Integer)
    gps_km: Mapped[float | None] = mapped_column(Float)
    difference_km: Mapped[float | None] = mapped_column(Float)
    missing_days: Mapped[int] = mapped_column(Integer)
    partial_days: Mapped[int] = mapped_column(Integer)
    units: Mapped[list] = mapped_column(JSON)
    day_only: Mapped[bool] = mapped_column(Boolean)
    active: Mapped[bool] = mapped_column(Boolean)
