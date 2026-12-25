from datetime import UTC, date, datetime, timedelta

import pytest

from zakaz.mileage_day import fetch_day
from zakaz.stels import GpsPoint, StelsError, StelsPayloadTooLarge, track_distance

DAY = date(2026, 11, 25)
MIDNIGHT = datetime(2026, 11, 24, 21, tzinfo=UTC)
NEXT = MIDNIGHT + timedelta(days=1)


class Source:
    def __init__(self, points=(), *, max_window=None, failure=None):
        self.points = list(points)
        self.max_window = max_window
        self.failure = failure
        self.calls = []

    async def positions(self, uid, start, end):
        self.calls.append((uid, start, end))
        if self.max_window and end - start > self.max_window:
            raise StelsPayloadTooLarge("fixture")
        if self.failure:
            raise self.failure
        return [p for p in self.points if start <= p.time <= end]


def fix(hours, lon=37.0, *, stopped=False):
    return GpsPoint(MIDNIGHT + timedelta(hours=hours), 55.0, lon, stopped=stopped)


async def test_two_days_split_midnight_trip_once():
    points = [fix(23.75, 37.0), fix(24.25, 37.01)]
    source = Source(points)
    a = await fetch_day(source, "u", DAY, now=NEXT + timedelta(days=2))
    b = await fetch_day(source, "u", DAY + timedelta(days=1), now=NEXT + timedelta(days=2))
    expected, _ = track_distance(points)
    assert a.fixes == b.fixes == 1
    assert a.state == b.state == "partial"
    assert a.distance_km == pytest.approx(expected / 2)
    assert a.distance_km + b.distance_km == pytest.approx(expected)
    assert a.last_at == b.first_at == NEXT
    assert a.segments[-1][1] == b.segments[0][0] == int(NEXT.timestamp() * 1000)


async def test_stopped_complete_and_gaps_have_different_evidence():
    stationary = [fix(h, stopped=True) for h in range(0, 25, 2)]
    complete = await fetch_day(Source(stationary), "u", DAY, now=NEXT)
    partial = await fetch_day(Source(stationary[:4] + stationary[5:]), "u", DAY, now=NEXT)
    single = await fetch_day(Source([fix(6)]), "u", DAY, now=NEXT)
    missing = await fetch_day(Source([fix(-1), fix(24)]), "u", DAY, now=NEXT)
    assert (complete.state, complete.fixes, complete.first_at, complete.last_at) == (
        "complete", 12, MIDNIGHT, NEXT,
    )
    assert complete.distance_km == 0
    assert (partial.state, partial.distance_km) == ("partial", 0)
    assert single.state == "partial" and single.fixes == 1 and single.segments == ()
    assert missing.state == "no_data" and missing.first_at is missing.last_at is None


async def test_early_run_and_late_packets_replace_day():
    source = Source([fix(23), fix(23.75, 37.01)])
    early = await fetch_day(source, "u", DAY, now=NEXT + timedelta(minutes=5))
    assert source.calls == [("u", MIDNIGHT - timedelta(hours=2), NEXT + timedelta(minutes=5))]
    assert early.last_at == fix(23.75).time
    source.points.append(fix(24.25, 37.02))
    revised = await fetch_day(source, "u", DAY, now=NEXT + timedelta(hours=3))
    assert source.calls[-1][2] == NEXT + timedelta(hours=2)
    assert revised.distance_km > early.distance_km and revised.last_at == NEXT


async def test_oversized_response_is_split_and_network_error_propagates():
    points = [fix(h, 37 + 0.002 * h) for h in range(25)]
    source = Source(points, max_window=timedelta(hours=8))
    split = await fetch_day(source, "u", DAY, now=NEXT + timedelta(hours=3))
    assert len(source.calls) > 2
    normal = await fetch_day(Source(points), "u", DAY, now=NEXT + timedelta(hours=3))
    assert split == normal
    offline = Source(failure=StelsError("offline"))
    with pytest.raises(StelsError, match="offline"):
        await fetch_day(offline, "u", DAY, now=NEXT)
    assert len(offline.calls) == 1


async def test_open_day_is_not_committed_as_closed():
    source = Source()
    with pytest.raises(ValueError):
        await fetch_day(source, "u", DAY, now=MIDNIGHT + timedelta(hours=23))
    assert source.calls == []
