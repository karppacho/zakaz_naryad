"""Daily STELS mileage for closed Moscow days, retaining distance and time only."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import fsum
from typing import Literal
from zoneinfo import ZoneInfo

from zakaz.stels import GpsPoint, StelsClient, StelsPayloadTooLarge, track_segments

_MOSCOW = ZoneInfo("Europe/Moscow")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)
# track_segments connects observations at most two hours apart.
_CONTEXT = timedelta(hours=2)

Segment = tuple[int, int, float]
DayState = Literal["complete", "partial", "no_data"]


@dataclass(frozen=True)
class DayTrack:
    day: date
    segments: tuple[Segment, ...]
    fixes: int
    first_at: datetime | None
    last_at: datetime | None
    state: DayState

    @property
    def distance_km(self) -> float:
        return fsum(km for _, _, km in self.segments)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Inclusive start and exclusive end of the business day, both in UTC."""
    start = datetime.combine(day, time.min, _MOSCOW)
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


async def _positions(client: StelsClient, uid: str, start: datetime, end: datetime) -> list[GpsPoint]:
    try:
        return await client.positions(uid, start, end)
    except StelsPayloadTooLarge:
        if end - start <= timedelta(minutes=1):
            raise
    midpoint = start + (end - start) / 2
    first = await _positions(client, uid, start, midpoint)
    first.extend(await _positions(client, uid, midpoint, end))
    return first


async def fetch_day(client: StelsClient, uid: str, day: date, *, now: datetime | None = None,
                    not_before: datetime | None = None) -> DayTrack:
    """Recalculate one day; a failed request raises and leaves stored evidence intact."""
    start, end = day_bounds(day)
    now = now if now is not None else datetime.now(UTC)
    if now.utcoffset() is None or now < end:
        raise ValueError("Для расчёта нужны завершённые московские сутки и текущее время с часовым поясом")
    # Do not let a fix from a previous owner form a segment over midnight.
    left_bound = start - _CONTEXT
    if not_before is not None:
        if not_before.utcoffset() is None or not_before >= end:
            raise ValueError("Недопустимая граница установки СТЕЛС")
        left_bound = max(left_bound, not_before)
    points = await _positions(client, uid, left_bound, min(now, end + _CONTEXT))
    segments = []
    earliest = latest = previous = None
    fixes = covered_ms = 0
    for point, distance in track_segments(points):
        at = point.time.astimezone(UTC)
        if distance is not None and previous is not None:
            left, right = max(previous, start), min(at, end)
            if left < right:
                km = distance * ((right - left) / (at - previous))
                a, b = (left - _EPOCH) // _MILLISECOND, (right - _EPOCH) // _MILLISECOND
                if a < b:
                    segments.append((a, b, km))
                    covered_ms += b - a
                    earliest = earliest or left
                    latest = right
        if start <= at < end:
            fixes += 1
            earliest = earliest or at
            latest = at
        previous = at
    state: DayState = "partial"
    if earliest is None:
        state = "no_data"
    elif covered_ms == (end - start) // _MILLISECOND:
        state = "complete"
    return DayTrack(day, tuple(segments), fixes, earliest, latest, state)
