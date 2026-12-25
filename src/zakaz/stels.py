"""Read WayRecall's object list and GPS history and measure travelled distance."""

import base64
import json
import math
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import groupby
from operator import attrgetter
from urllib.parse import urlsplit

import aiohttp


class StelsError(Exception):
    """The configured STELS server did not return usable data."""


class StelsPayloadTooLarge(StelsError):
    """A smaller history window may fit within the server or local response limit."""


class StelsHttpError(StelsError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"STELS вернул HTTP {status}")


@dataclass(frozen=True)
class StelsObject:
    uid: str
    plate: str
    name: str = ""
    custom_name: str = ""


@dataclass(frozen=True)
class GpsPoint:
    time: datetime
    lat: float
    lon: float
    stopped: bool = False


def _timestamp(value: object) -> datetime:
    if isinstance(value, str) and not value.isdecimal():
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() is None:
            raise ValueError("Missing time zone")
        return timestamp.astimezone(UTC)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("Missing timestamp")
    return datetime.fromtimestamp(float(value) / 1000, UTC)


def _valid_coordinates(lat: float, lon: float) -> bool:
    return -90 <= lat <= 90 and -180 <= lon <= 180 and (lat, lon) != (0, 0)


def _point(row: dict) -> GpsPoint | None:
    try:
        if row.get("sat") is not None and float(row["sat"]) < 3:
            return None
        if isinstance(row["lat"], bool) or isinstance(row["lon"], bool):
            return None
        lat, lon = float(row["lat"]), float(row["lon"])
        if _valid_coordinates(lat, lon):
            return GpsPoint(_timestamp(row["time"]), lat, lon, row.get("speed") in (0, "0"))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        pass
    return None


class StelsClient:
    def __init__(self, base_url: str, username: str, password: str):
        url = urlsplit(base_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment):
            raise ValueError("Для STELS нужен адрес HTTPS без реквизитов доступа и параметров")
        if not username or ":" in username or not password:
            raise ValueError("Укажите учётную запись STELS")
        self.base_url = base_url.rstrip("/")
        encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        self._authorization = f"Basic {encoded}"
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _rows(self, method: str, params: dict | None = None) -> list[dict]:
        if self._session is None:
            raise RuntimeError("Откройте StelsClient через async with")
        try:
            async with self._session.get(
                f"{self.base_url}/{method}", params=params,
                headers={"Authorization": self._authorization}, allow_redirects=False,
            ) as response:
                if response.status == 413:
                    raise StelsPayloadTooLarge("STELS вернул HTTP 413")
                if response.status != 200:
                    raise StelsHttpError(response.status)
                payload = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    payload.extend(chunk)
                    if len(payload) > 16 * 1024 * 1024:
                        raise StelsPayloadTooLarge("Ответ STELS превышает лимит размера")
                rows = json.loads(payload)
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise StelsError("STELS вернул неожиданный формат ответа")
                return rows
        except (aiohttp.ClientError, OSError, TimeoutError):
            raise StelsError("Не удалось получить данные STELS") from None
        except (ValueError, UnicodeError):
            raise StelsError("STELS вернул некорректный JSON") from None

    async def list_objects(self) -> list[StelsObject]:
        rows = await self._rows("getobjectsdata")
        if rows and not any("uid" in row for row in rows):
            raise StelsError("В ответе STELS отсутствует идентификатор машины")
        objects = []
        for row in rows:
            uid, plate, name, custom_name = (row.get(field) for field in ("uid", "gosnumber", "name", "customName"))
            if not isinstance(uid, str) or not uid.strip():
                continue
            fields = tuple(value.strip() if isinstance(value, str) else "" for value in (plate, name, custom_name))
            objects.append(StelsObject(uid.strip(), *fields))
        return objects

    async def positions(self, uid: str, start: datetime, end: datetime) -> list[GpsPoint]:
        if not uid or start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("Для истории STELS нужны UID и период с часовым поясом")
        rows = await self._rows("getPositions", {
            "uid": uid, "dateFrom": int(start.timestamp() * 1000),
            "dateTo": int(end.timestamp() * 1000),
        })
        if rows and not any("time" in row for row in rows):
            raise StelsError("В истории STELS отсутствует время измерения")
        points = [point for row in rows if (point := _point(row)) is not None]
        return sorted((p for p in points if start <= p.time <= end), key=attrgetter("time"))


def _distance_km(first: GpsPoint, second: GpsPoint) -> float:
    lat_a, lat_b = math.radians(first.lat), math.radians(second.lat)
    lon_diff = math.radians(second.lon - first.lon)
    chord = (math.sin((lat_b - lat_a) / 2) ** 2
             + math.cos(lat_a) * math.cos(lat_b) * math.sin(lon_diff / 2) ** 2)
    return 12742.0 * math.asin(math.sqrt(min(1.0, chord)))


def track_segments(
    points: Iterable[GpsPoint], previous: GpsPoint | None = None,
) -> Iterator[tuple[GpsPoint, float | None]]:
    """Yield accepted fixes and distance from the last connected fix, if there is one."""
    valid = (p for p in points if p.time.utcoffset() is not None and _valid_coordinates(p.lat, p.lon))
    last = previous
    for moment, fixes in groupby(sorted(valid, key=attrgetter("time")), attrgetter("time")):
        if last is not None and moment <= last.time:
            continue
        point = next(fixes)
        if any((p.lat, p.lon) != (point.lat, point.lon) for p in fixes):
            continue
        segment = None
        if last is not None and moment - last.time <= timedelta(hours=2):
            segment = _distance_km(last, point)
            elapsed_hours = (moment - last.time).total_seconds() / 3600
            if segment > 250 * elapsed_hours:
                continue  # An isolated jump must not become the start of the next segment.
            if last.stopped and point.stopped and segment < 0.1:
                segment = 0.0
        # After a long outage start a new segment instead of drawing a diagonal across it.
        last = point
        yield point, segment


def track_distance(
    points: Iterable[GpsPoint], previous: GpsPoint | None = None,
) -> tuple[float, GpsPoint | None]:
    """Measure a window, carrying the previous accepted fix across window boundaries."""
    distance = 0.0
    last = previous
    for last, segment in track_segments(points, previous):
        if segment is not None:
            distance += segment
    return distance, last
