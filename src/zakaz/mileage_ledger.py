"""Durable odometer events and versioned STELS tracks per Moscow day."""

from __future__ import annotations

import math
import struct
import zlib
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from itertools import groupby
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    String,
    case,
    func,
    inspect,
    null,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from zakaz.storage import Base

if TYPE_CHECKING:
    from zakaz.maintenance_source import MileageReading
    from zakaz.mileage_day import DayTrack

_MOSCOW = ZoneInfo("Europe/Moscow")
_RECORD = struct.Struct("<IId")  # two millisecond offsets within a day, distance in km
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TRACK_ALGORITHM = 1
Segment = tuple[int, int, float]


class MileageDayRow(Base):
    __tablename__ = "mileage_days"

    plate: Mapped[str] = mapped_column(String(32), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    uid: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    km: Mapped[float] = mapped_column(Float)
    points: Mapped[int] = mapped_column(Integer)
    segment_count: Mapped[int] = mapped_column(Integer)
    covered_ms: Mapped[int] = mapped_column(Integer)
    first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    packed_segments: Mapped[bytes] = mapped_column(LargeBinary)


class StelsTrackVersion(Base):
    __tablename__ = "mileage_stels_track_versions"

    plate: Mapped[str] = mapped_column(String(32), primary_key=True)
    binding_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    uid: Mapped[str] = mapped_column(String(128), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(16))
    km: Mapped[float] = mapped_column(Float)
    points: Mapped[int] = mapped_column(Integer)
    segment_count: Mapped[int] = mapped_column(Integer)
    covered_ms: Mapped[int] = mapped_column(Integer)
    first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    usable: Mapped[bool] = mapped_column(Boolean)
    algorithm: Mapped[int] = mapped_column(Integer)
    packed_segments: Mapped[bytes] = mapped_column(LargeBinary)


class MileageReadingRow(Base):
    __tablename__ = "mileage_readings"

    plate: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    gps_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    mileage: Mapped[int] = mapped_column(Integer)
    day_only: Mapped[bool]
    services: Mapped[list] = mapped_column(JSON)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool]


class MileageReadingBatch(Base):
    __tablename__ = "mileage_reading_batches"

    plate: Mapped[str] = mapped_column(String(32), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


@dataclass(frozen=True)
class DayState:
    status: str
    checked_at: datetime
    km: float
    points: int


@dataclass(frozen=True)
class MileageSpan:
    km: float
    segments: int
    covered_seconds: float
    missing_days: int
    partial_days: int
    last_at: datetime | None
    gaps: tuple[tuple[datetime, datetime], ...] = ()


@dataclass(frozen=True)
class TrackWindow:
    """A proved ownership interval [start, end) and the key of its saved track.

    Strict edges mark physical boundaries where a segment clipped at Moscow
    midnight cannot be trusted. Only the outer edges of a continuous run count.
    Legacy days and cross-key reads require explicitly approved history.
    """

    start: datetime
    end: datetime
    binding_since: datetime
    strict_start: bool = False
    strict_end: bool = False
    accepted_history: bool = False


@dataclass(frozen=True)
class _TrackDay:
    digest: str | None
    status: str
    km: float
    segment_count: int
    covered_ms: int
    packed_segments: bytes | None
    complete_versions: int | None


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Mileage timestamps must include a time zone")
    return value.astimezone(UTC)


def _from_db(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def _ms(value: datetime) -> int:
    return (_utc(value) - _EPOCH) // timedelta(milliseconds=1)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, _MOSCOW).astimezone(UTC)


def _pack(segments: Sequence[Segment], base: int) -> bytes:
    return zlib.compress(b"".join(_RECORD.pack(a - base, b - base, km) for a, b, km in segments))


def _unpack(blob: bytes, base: int) -> list[Segment]:
    return [(a + base, b + base, km) for a, b, km in _RECORD.iter_unpack(zlib.decompress(blob))]


async def _has_track_versions(session):
    connection = await session.connection()
    return await connection.run_sync(lambda conn: inspect(conn).has_table(StelsTrackVersion.__tablename__))


def _valid_day_segments(segments: Sequence[Segment], base: int, limit: int) -> bool:
    last = base
    for a, b, km in segments:
        if not (last <= a < b <= limit and math.isfinite(km) and km >= 0):
            return False
        last = b
    return True


def _day_values(track: DayTrack, checked_at: datetime) -> dict:
    start = _midnight(track.day)
    end = _midnight(track.day + timedelta(days=1))
    base, limit = _ms(start), _ms(end)
    if not _valid_day_segments(track.segments, base, limit):
        raise ValueError("Invalid or overlapping daily mileage segments")
    if track.fixes < 0 or track.state not in {"complete", "partial", "no_data"}:
        raise ValueError("Invalid daily track")
    if track.state == "no_data" and (track.segments or track.fixes):
        raise ValueError("Empty track contains GPS observations")
    first_at, last_at = track.first_at, track.last_at
    if first_at is not None and last_at is not None:
        first_at, last_at = _utc(first_at), _utc(last_at)
    if (first_at is None) != (last_at is None):
        raise ValueError("Missing track boundary")
    if first_at is not None and not (start <= _utc(first_at) <= _utc(last_at) <= end):
        raise ValueError("GPS observation outside Moscow day")
    return dict(
        status=track.state,
        km=math.fsum(km for _, _, km in track.segments),
        points=track.fixes,
        segment_count=len(track.segments),
        covered_ms=sum(b - a for a, b, _ in track.segments),
        first_at=first_at,
        last_at=last_at,
        checked_at=_utc(checked_at),
        packed_segments=_pack(track.segments, base),
    )


def _track_runs(windows: Sequence[TrackWindow]) -> list[list[TrackWindow]]:
    ordered = sorted(
        (
            TrackWindow(
                _utc(window.start), _utc(window.end), _utc(window.binding_since),
                strict_start=window.strict_start, strict_end=window.strict_end,
                accepted_history=window.accepted_history,
            )
            for window in windows
        ),
        key=lambda window: window.start,
    )
    runs: list[list[TrackWindow]] = []
    for window in ordered:
        if window.end <= window.start or window.binding_since > window.start:
            raise ValueError("Invalid authorized mileage window")
        if not runs or runs[-1][-1].end < window.start:
            runs.append([window])
            continue

        previous = runs[-1][-1]
        if previous.end > window.start:
            raise ValueError("Overlapping authorized mileage windows")
        if (
            previous.binding_since == window.binding_since
            and previous.accepted_history == window.accepted_history
        ):
            runs[-1][-1] = TrackWindow(
                previous.start, window.end, window.binding_since,
                strict_start=previous.strict_start, strict_end=window.strict_end,
                accepted_history=window.accepted_history,
            )
        else:
            runs[-1].append(window)
    return runs


def _track_sources(
    run: list[TrackWindow], day_start: datetime, day_end: datetime,
    tracks: dict[datetime | None, _TrackDay | None],
):
    windows = [window for window in run if window.start < day_end and day_start < window.end]
    recorded_keys = {window.binding_since for window in windows if window.binding_since in tracks}
    borrowed_key = None
    if len(recorded_keys) == 1:
        key, = recorded_keys
        track = tracks[key]
        if (
            track and track.complete_versions == 1 and track.status == "complete"
            and track.covered_ms == _ms(day_end) - _ms(day_start)
        ):
            borrowed_key = key

    def read_key(window: TrackWindow) -> datetime | None:
        if not window.accepted_history or window.binding_since in tracks:
            return window.binding_since
        return borrowed_key

    for key, group in groupby(windows, read_key):
        track = tracks.get(key)
        if track is None:
            continue
        group_windows = list(group)
        left, right = group_windows[0], group_windows[-1]
        borrowed = False
        if key is None:
            # The legacy segments must stay within the approved interval. Only
            # real ownership edges, not permission changes, are strict at midnight.
            first = replace(left, strict_start=left is run[0] and left.strict_start)
            last = replace(right, strict_end=right is run[-1] and right.strict_end)
        else:
            first, last = run[0], run[-1]
            borrowed = any(window.binding_since != key for window in group_windows)
        yield key, track, left.start, right.end, first, last, borrowed


def _window_parts(
    segments: Sequence[Segment], day_start: datetime, day_end: datetime, left: datetime, right: datetime,
    first_window: TrackWindow, last_window: TrackWindow,
) -> Iterator[tuple[datetime, datetime, float, int]]:
    for start_ms, end_ms, km in segments:
        segment_start = _EPOCH + timedelta(milliseconds=start_ms)
        segment_end = _EPOCH + timedelta(milliseconds=end_ms)
        # At a strict midnight edge the saved segment could be an interpolation
        # across the installation/pause rather than an observed fix at midnight.
        if (
            segment_start < first_window.start or segment_end > last_window.end
            or (first_window.strict_start and segment_start == day_start == first_window.start)
            or (last_window.strict_end and segment_end == day_end == last_window.end)
        ):
            continue
        begin, finish = max(left, segment_start), min(right, segment_end)
        if begin < finish:
            yield begin, finish, km * ((finish - begin) / (segment_end - segment_start)), 1


def _checked_segments(blob: bytes, track: _TrackDay, base: int, limit: int) -> list[Segment]:
    # A fallback must not establish coverage from its status or aggregate alone.
    try:
        segments = _unpack(blob, base)
        if (
            len(segments) == track.segment_count
            and _valid_day_segments(segments, base, limit)
            and sum(end - start for start, end, _ in segments) == track.covered_ms
            and math.isclose(math.fsum(distance for _, _, distance in segments), track.km)
        ):
            return segments
    except (OverflowError, struct.error, zlib.error):
        pass
    return []


def _version_rows(plate, uid, start, end, binding_keys):
    row = StelsTrackVersion
    by_version_day = (row.binding_since, row.day)
    equally_supported = (*by_version_day, row.covered_ms, row.segment_count, row.points)
    spread = func.max(row.km).over(partition_by=equally_supported) - func.min(row.km).over(
        partition_by=equally_supported
    )
    chosen = select(
        row.binding_since, row.day, row.digest,
        case((spread > 0.001, "track_review"), else_=row.status).label("status"),
        row.km, row.points, row.segment_count, row.covered_ms, row.last_at, row.packed_segments,
        func.max(row.last_checked_at).over(partition_by=by_version_day).label("checked_at"),
        func.row_number().over(
            partition_by=by_version_day,
            order_by=(row.covered_ms.desc(), row.segment_count.desc(), row.points.desc(),
                      row.checked_at, row.digest),
        ).label("position"),
    ).where(
        row.plate == plate, row.uid == uid, row.binding_since.in_(binding_keys),
        row.day.between(start, end), row.usable.is_(True), row.algorithm == _TRACK_ALGORITHM,
    ).subquery().c
    return select(*chosen).where(chosen.position == 1).subquery()


def _window_version_rows(plate, uid, start, end, binding_keys, boundary_days, accepted):
    ranked = _version_rows(plate, uid, start, end, binding_keys)
    row = ranked.c
    packed = case(
        (or_(row.day.in_(boundary_days), row.status != "complete"), row.packed_segments), else_=None,
    )
    values = (row.digest, row.status, row.km, row.segment_count, row.covered_ms, packed)
    if not accepted:
        return select(row.binding_since, row.day, *values, null()).where(row.status.in_(("complete", "partial")))

    # Preserve the existence of even rejected versions, which cannot authorize
    # another key to overwrite a day's own evidence.
    version = StelsTrackVersion
    complete = case((
        (version.status == "complete") & version.usable.is_(True) & (version.algorithm == _TRACK_ALGORITHM),
        1,
    ))
    recorded = select(
        version.binding_since, version.day, func.count(complete).label("complete_versions"),
    ).where(
        version.plate == plate, version.uid == uid, version.binding_since.in_(binding_keys),
        version.day.between(start, end),
    ).group_by(version.binding_since, version.day).subquery()
    return select(
        recorded.c.binding_since, recorded.c.day, *values, recorded.c.complete_versions,
    ).select_from(recorded).outerjoin(
        ranked, (row.binding_since == recorded.c.binding_since) & (row.day == recorded.c.day),
    )


def _accepted_day_rows(plate, uid, day_ranges, has_versions):
    day = MileageDayRow
    query = select(
        null().label("binding_since"), day.day, null().label("digest"), day.status,
        day.km, day.segment_count, day.covered_ms, day.packed_segments, null(),
    ).where(
        day.plate == plate, day.uid == uid,
        or_(*(day.day.between(first, last) for first, last in day_ranges)),
        day.status.in_(("complete", "partial")),
    )
    if has_versions:
        version = StelsTrackVersion
        # A conflicting, stale, or differently keyed version still prevents
        # legacy observations from masking that day's new evidence.
        query = query.where(~select(1).where(
            version.plate == day.plate, version.uid == day.uid, version.day == day.day,
        ).exists())
    return query


class MileageLedger:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def save_day(
        self, plate: str, uid: str, track: DayTrack, *, checked_at: datetime,
        binding_since: datetime | None = None, proof_check=None,
    ) -> bool:
        if not plate or not uid:
            raise ValueError("Missing vehicle identity")
        values = _day_values(track, checked_at)
        async with self.sessions.begin() as session:
            if binding_since is not None and await _has_track_versions(session):
                binding_since = _utc(binding_since)
                if _midnight(track.day + timedelta(days=1)) <= binding_since:
                    raise ValueError("GPS day precedes the binding")
                return await self._record_version(session, plate, uid, track.day, binding_since, values, proof_check)
            if proof_check is not None:
                raise ValueError("Для восстановления нужны версии треков")
            return await self._record_legacy_day(session, plate, uid, track.day, values)

    async def _record_legacy_day(self, session, plate, uid, day, values):
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        stmt = insert(MileageDayRow).values(plate=plate, day=day, uid=uid, **values)
        if await session.scalar(stmt.on_conflict_do_nothing().returning(MileageDayRow.plate)) is not None:
            return True
        row = await session.get(MileageDayRow, (plate, day), with_for_update=True)
        if row.uid != uid or values["checked_at"] <= _from_db(row.checked_at):
            return False
        # Older schemas cannot archive a replacement. Preserve their existing observations.
        if not row.points and not row.segment_count:
            for field, value in values.items():
                setattr(row, field, value)
        else:
            row.checked_at = values["checked_at"]
        return True

    async def _record_version(self, session, plate, uid, day, binding_since, values, proof_check=None):
        version = StelsTrackVersion
        if session.get_bind().dialect.name == "postgresql":
            if proof_check is not None:
                await session.execute(text("SELECT pg_advisory_xact_lock(315, 1)"))
            await session.execute(text("SELECT pg_advisory_xact_lock(315, 2)"))
            insert = pg_insert
        else:
            from zakaz.fill_jobs import lock_sqlite_writer

            await lock_sqlite_writer(session)
            insert = sqlite_insert
        if proof_check is not None:
            await proof_check(session)
        key = dict(plate=plate, binding_since=binding_since, uid=uid, day=day)
        newest = await session.scalar(select(func.max(version.last_checked_at)).filter_by(**key))
        checked = values["checked_at"]
        usable = newest is None or checked > _from_db(newest)
        description = (values["status"], values["points"], values["first_at"], values["last_at"])
        digest = sha256(repr((_TRACK_ALGORITHM, *description)).encode() + values["packed_segments"]).hexdigest()
        statement = insert(version).values(
            **key, digest=digest, last_checked_at=checked, usable=usable, algorithm=_TRACK_ALGORITHM, **values,
        )
        conflict_keys = [version.plate, version.binding_since, version.uid, version.day, version.digest]
        if usable:
            statement = statement.on_conflict_do_update(
                index_elements=conflict_keys, set_={"last_checked_at": checked, "usable": True},
            )
        else:
            statement = statement.on_conflict_do_nothing(index_elements=conflict_keys)
        await session.execute(statement)
        return usable

    async def _day_rows(self, session, plate, uid, start, end, binding_since):
        if binding_since is None:
            legacy = MileageDayRow.__table__.c
            return select(*legacy).where(
                legacy.plate == plate, legacy.uid == uid, legacy.day.between(start, end)
            ).subquery().c
        if not await _has_track_versions(session):
            return None
        return _version_rows(plate, uid, start, end, (_utc(binding_since),)).c

    async def day_states(
        self, plate: str, uid: str, start: date, end: date, *, binding_since: datetime | None = None,
    ) -> dict[date, DayState]:
        async with self.sessions() as session:
            row = await self._day_rows(session, plate, uid, start, end, binding_since)
            if row is None:
                return {}
            items = await session.execute(select(row.day, row.status, row.checked_at, row.km, row.points))
            return {
                d: DayState(status, _from_db(at), km, points) for d, status, at, km, points in items
            }

    async def distance(
        self, plate: str, uid: str, start: datetime, end: datetime, *,
        binding_since: datetime | None = None, binding_until: datetime | None = None,
    ) -> MileageSpan:
        start, end = _utc(start), _utc(end)
        if end < start:
            raise ValueError("Invalid odometer interval")
        binding_floor = None
        if binding_since is not None:
            start = max(start, _utc(binding_since))
            binding_floor = _ms(binding_since) + bool(binding_since.microsecond % 1000)
        binding_cap = None
        if binding_until is not None:
            end = min(end, _utc(binding_until))
            binding_cap = _ms(binding_until)
        if end <= start:
            return MileageSpan(0, 0, 0, 0, 0, None)
        first = start.astimezone(_MOSCOW).date()
        final = (end - timedelta(microseconds=1)).astimezone(_MOSCOW).date()
        total_days = (final - first).days + 1
        km_parts = []
        count = covered = partial = present = 0
        last_at = None
        async with self.sessions() as session:
            row = await self._day_rows(session, plate, uid, first, final, binding_since)
            if row is None:
                return MileageSpan(0, 0, 0, total_days, 0, None)
            boundary_days = []
            if start != _midnight(first):
                boundary_days.append(first)
            if end != _midnight(final + timedelta(days=1)):
                boundary_days.append(final)
            packed = case((or_(row.day.in_(boundary_days), row.status != "complete"), row.packed_segments), else_=None)
            query = (
                select(
                    row.day,
                    row.status,
                    row.km,
                    row.segment_count,
                    row.covered_ms,
                    packed,
                )
                .order_by(row.day)
            )
            for day, status, km, segments, duration, blob in (
                await session.execute(query)
            ).all():
                if status in {"no_data", "track_review"}:
                    continue
                a = _midnight(day)
                b = _midnight(day + timedelta(days=1))
                if blob is None:
                    measured_at = b
                    if segments:
                        km_parts.append(km)
                        count += segments
                        covered += duration
                else:
                    left, right = _ms(start), _ms(end)
                    measured_at = None
                    segments = 0
                    duration = 0
                    for x, y, distance in _unpack(blob, _ms(a)):
                        if ((binding_floor is not None and x < binding_floor)
                                or (binding_cap is not None and y > binding_cap)):
                            continue
                        lo, hi = max(x, left), min(y, right)
                        if hi > lo:
                            covered += hi - lo
                            duration += hi - lo
                            segments += 1
                            km_parts.append(distance * (hi - lo) / (y - x))
                            measured_at = _EPOCH + timedelta(milliseconds=hi)
                    count += segments
                if segments:
                    present += 1
                    partial += int(duration < _ms(min(b, end)) - _ms(max(a, start)))
                    if measured_at is not None:
                        last_at = measured_at
        return MileageSpan(
            math.fsum(km_parts), count, covered / 1000, total_days - present, partial, last_at
        )

    async def distance_windows(
        self, plate: str, uid: str, start: datetime, end: datetime, windows: Sequence[TrackWindow],
    ) -> MileageSpan:
        """Read only the proved windows for this vehicle and device, without modifying tracks.

        Touching windows assert uninterrupted ownership. Supply their actual bounds, not
        day/odometer-clipped bounds, so observation segments can cross the query boundaries.
        """
        start, end = _utc(start), _utc(end)
        if end < start:
            raise ValueError("Invalid odometer interval")
        runs = _track_runs(windows)
        if end == start:
            return MileageSpan(0, 0, 0, 0, 0, None)

        first = start.astimezone(_MOSCOW).date()
        final = (end - timedelta(microseconds=1)).astimezone(_MOSCOW).date()
        total_days = (final - first).days + 1
        binding_keys = set()
        boundary_days = set()
        accepted_days = []
        for run in runs:
            first_window, last_window = run[0], run[-1]
            allow_other_keys = False
            first_day = first_window.start.astimezone(_MOSCOW).date()
            last_midnight = last_window.end.astimezone(_MOSCOW).date()
            if first_window.strict_start and first_window.start == _midnight(first_day):
                boundary_days.add(first_day)
            if last_window.strict_end and last_window.end == _midnight(last_midnight):
                boundary_days.add(last_midnight - timedelta(days=1))
            for window in run:
                left, right = max(start, window.start), min(end, window.end)
                if left >= right:
                    continue
                binding_keys.add(window.binding_since)
                if window.accepted_history:
                    allow_other_keys = True
                    accepted_days.append((
                        left.astimezone(_MOSCOW).date(),
                        (right - timedelta(microseconds=1)).astimezone(_MOSCOW).date(),
                    ))
                for boundary in (left, right):
                    day = boundary.astimezone(_MOSCOW).date()
                    if boundary != _midnight(day):
                        boundary_days.add(day)
            if allow_other_keys:
                # The only saved daily version may belong to a key whose window
                # starts later that day, even after the requested interval ends.
                binding_keys.update(window.binding_since for window in run)

        if not binding_keys:
            return MileageSpan(0, 0, 0, total_days, 0, None, ((start, end),))

        km_parts = []
        covered_by_day = defaultdict(timedelta)
        gaps = []
        count = 0
        last_at = None
        async with self.sessions() as session:
            has_versions = await _has_track_versions(session)
            query = None
            if has_versions:
                query = _window_version_rows(
                    plate, uid, first, final, binding_keys, boundary_days, bool(accepted_days),
                )
            if accepted_days:
                legacy = _accepted_day_rows(plate, uid, accepted_days, has_versions)
                query = legacy if query is None else query.union_all(legacy)
            if query is None:
                return MileageSpan(0, 0, 0, total_days, 0, None, ((start, end),))

            by_day = defaultdict(dict)
            for key, day, digest, status, km, segments, duration, blob, versions in await session.execute(query):
                by_day[day][_from_db(key)] = (
                    _TrackDay(digest, status, km, segments, duration, blob, versions)
                    if status in {"complete", "partial"} else None
                )

            for run in runs:
                for day, tracks in sorted(by_day.items()):
                    day_start, day_end = _midnight(day), _midnight(day + timedelta(days=1))
                    base, limit = _ms(day_start), _ms(day_end)
                    for key, track, window_start, window_end, first_window, last_window, borrowed in _track_sources(
                        run, day_start, day_end, tracks,
                    ):
                        left = max(start, window_start, day_start)
                        right = min(end, window_end, day_end)
                        if left >= right:
                            continue
                        blob = track.packed_segments
                        if (
                            key is not None and not borrowed and blob is None
                            and left == day_start and right == day_end and track.covered_ms == limit - base
                        ):
                            parts = ((day_start, day_end, track.km, track.segment_count),)
                        else:
                            if blob is None:
                                version = StelsTrackVersion
                                blob = await session.scalar(select(version.packed_segments).filter_by(
                                    plate=plate, uid=uid, binding_since=key, day=day, digest=track.digest,
                                ))
                            unpacked = (
                                _checked_segments(blob, track, base, limit)
                                if key is None or borrowed else _unpack(blob, base)
                            )
                            parts = _window_parts(unpacked, day_start, day_end, left, right, first_window, last_window)
                        for begin, finish, km_part, segment_count in parts:
                            cursor = last_at or start
                            if cursor < begin:
                                gaps.append((cursor, begin))
                            last_at = finish
                            covered_by_day[day] += finish - begin
                            km_parts.append(km_part)
                            count += segment_count

        cursor = last_at or start
        if cursor < end:
            gaps.append((cursor, end))
        partial = sum(
            duration < min(end, _midnight(day + timedelta(days=1))) - max(start, _midnight(day))
            for day, duration in covered_by_day.items()
        )
        covered = sum(covered_by_day.values(), timedelta())
        return MileageSpan(
            math.fsum(km_parts), count, covered.total_seconds(), total_days - len(covered_by_day),
            partial, last_at, tuple(gaps),
        )

    async def save_readings(
        self, plate: str, readings: Iterable[MileageReading], *, checked_at: datetime
    ) -> bool:
        """Publish a complete successful 1C snapshot, keeping withdrawals as inactive events."""
        if not plate:
            raise ValueError("Missing vehicle identity")
        checked_at = _utc(checked_at)
        async with self.sessions.begin() as session:
            insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            batch = insert(MileageReadingBatch).values(plate=plate, checked_at=checked_at)
            claimed = await session.scalar(
                batch.on_conflict_do_update(
                    index_elements=["plate"],
                    set_={"checked_at": checked_at},
                    where=MileageReadingBatch.checked_at < checked_at,
                ).returning(MileageReadingBatch.plate)
            )
            if claimed is None:
                return False
            ids = set()
            for reading in readings:
                if not reading.event_id or reading.event_id in ids or reading.mileage <= 0:
                    raise ValueError("Invalid 1C odometer reading")
                ids.add(reading.event_id)
                values = dict(
                    measured_at=_utc(reading.measured_at),
                    gps_from=_utc(reading.gps_from),
                    mileage=reading.mileage,
                    services=list(reading.services),
                    day_only=reading.day_only,
                    checked_at=checked_at,
                    active=True,
                )
                stmt = insert(MileageReadingRow).values(
                    plate=plate, event_id=reading.event_id, **values
                )
                await session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["plate", "event_id"],
                        set_=values,
                        where=MileageReadingRow.checked_at < checked_at,
                    )
                )
            await session.execute(
                update(MileageReadingRow)
                .where(
                    MileageReadingRow.plate == plate,
                    MileageReadingRow.active.is_(True),
                    MileageReadingRow.checked_at < checked_at,
                )
                .values(active=False, checked_at=checked_at)
            )
            return True

    async def readings(self, plate: str) -> list[MileageReading]:
        from zakaz.maintenance_source import MileageReading

        async with self.sessions() as session:
            rows = await session.scalars(
                select(MileageReadingRow)
                .where(MileageReadingRow.plate == plate, MileageReadingRow.active.is_(True))
                .order_by(MileageReadingRow.gps_from, MileageReadingRow.event_id)
            )
            return [
                MileageReading(
                    event_id=r.event_id,
                    measured_at=_from_db(r.measured_at),
                    gps_from=_from_db(r.gps_from),
                    mileage=r.mileage,
                    day_only=r.day_only,
                    services=tuple(r.services),
                )
                for r in rows
            ]
