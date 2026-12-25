"""Persist the STELS distance measured since the last known 1C odometer reading."""

from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite

from sqlalchemy import Boolean, DateTime, Float, Integer, String, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

Point = tuple[datetime, float, float, bool]


class TrackingBase(DeclarativeBase):
    """Schema of the isolated SQLite file used for mileage calculations."""


class MaintenanceCursorRow(TrackingBase):
    __tablename__ = "maintenance_tracking"

    vehicle_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    uid: Mapped[str] = mapped_column(String(128))
    anchor_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    anchor_km: Mapped[int] = mapped_column(Integer)
    through: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    distance_km: Mapped[float] = mapped_column(Float)
    point_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    stopped: Mapped[bool | None] = mapped_column(Boolean)
    revision: Mapped[int] = mapped_column(Integer)


@dataclass(frozen=True)
class TrackCursor:
    vehicle_key: str
    uid: str
    anchor_at: datetime
    anchor_km: int
    through: datetime
    distance_km: float
    last_point: Point | None
    revision: int


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("STELS timestamps must include a timezone")
    return value.astimezone(UTC)


def _from_db(value: datetime) -> datetime:
    # SQLite drops the timezone of stored UTC values. PostgreSQL preserves it.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _cursor(row: MaintenanceCursorRow) -> TrackCursor:
    point = (_from_db(row.point_at), row.lat, row.lon, row.stopped) if row.point_at is not None else None
    return TrackCursor(row.vehicle_key, row.uid, _from_db(row.anchor_at), row.anchor_km,
                       _from_db(row.through), row.distance_km, point, row.revision)


class MaintenanceStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def get_cursor(self, vehicle_key: str) -> TrackCursor | None:
        async with self.sessions() as session:
            row = await session.get(MaintenanceCursorRow, vehicle_key)
            return _cursor(row) if row is not None else None

    async def reset_cursor(
        self, vehicle_key: str, uid: str, anchor_at: datetime, anchor_km: int,
        previous: TrackCursor | None,
    ) -> TrackCursor | None:
        """Start from a newly observed 1C reading, using compare-and-swap."""
        anchor_at = _utc(anchor_at)
        if not vehicle_key or not uid or anchor_km < 0:
            raise ValueError("Missing vehicle or invalid odometer reading")
        if previous is not None:
            if previous.vehicle_key != vehicle_key or anchor_at < previous.anchor_at:
                return None
            if (uid, anchor_at, anchor_km) == (previous.uid, previous.anchor_at, previous.anchor_km):
                current = await self.get_cursor(vehicle_key)
                return current if current == previous else None
        values = dict(uid=uid, anchor_at=anchor_at, anchor_km=anchor_km, through=anchor_at,
                      distance_km=0.0, point_at=None, lat=None, lon=None, stopped=None)
        revision = previous.revision + 1 if previous is not None else 1
        async with self.sessions.begin() as session:
            if previous is None:
                stmt = sqlite_insert(MaintenanceCursorRow).values(vehicle_key=vehicle_key).on_conflict_do_nothing()
            else:
                stmt = update(MaintenanceCursorRow).where(
                    MaintenanceCursorRow.vehicle_key == vehicle_key, MaintenanceCursorRow.revision == previous.revision)
            saved = await session.scalar(stmt.values(**values, revision=revision).returning(MaintenanceCursorRow))
            return _cursor(saved) if saved is not None else None

    async def advance_cursor(
        self, previous: TrackCursor, through: datetime, delta_km: float, last_point: Point | None,
    ) -> TrackCursor | None:
        """Commit one successfully read window once. Preserve its last usable point across restarts."""
        through = _utc(through)
        if through <= previous.through or not isfinite(delta_km) or delta_km < 0:
            raise ValueError("Invalid mileage window")
        at, lat, lon, stopped = None, None, None, None
        if last_point is not None:
            at, lat, lon, stopped = last_point
            at = _utc(at)
            if (at < previous.anchor_at or at > through or not -90 <= lat <= 90
                    or not -180 <= lon <= 180 or (previous.last_point and at < previous.last_point[0])):
                raise ValueError("Last position falls outside the mileage window")
        async with self.sessions.begin() as session:
            stmt = update(MaintenanceCursorRow).where(
                MaintenanceCursorRow.vehicle_key == previous.vehicle_key,
                MaintenanceCursorRow.revision == previous.revision,
            ).values(through=through, distance_km=MaintenanceCursorRow.distance_km + delta_km,
                     point_at=at, lat=lat, lon=lon, stopped=stopped, revision=previous.revision + 1)
            saved = await session.scalar(stmt.returning(MaintenanceCursorRow))
            return _cursor(saved) if saved is not None else None
