import json
from datetime import UTC, datetime, timedelta

import pytest

from zakaz.stels import (
    GpsPoint,
    StelsClient,
    StelsError,
    StelsObject,
    StelsPayloadTooLarge,
    track_distance,
)

START = datetime(2026, 11, 27, tzinfo=UTC)


class FakeResponse:
    def __init__(self, payload, status=200):
        self.body = json.dumps(payload).encode()
        self.status = status
        self.content = self

    async def iter_chunked(self, size):
        yield self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.responses)

    async def close(self):
        self.closed = True


def point(minutes, lon, stopped=False):
    return GpsPoint(START + timedelta(minutes=minutes), 55.0, lon, stopped)


async def test_stels_history_contract_and_request_boundaries(monkeypatch):
    unix_ms = int(START.timestamp() * 1000)
    common = {"lat": 55, "lon": 37, "sat": 6}
    session = FakeSession([
        FakeResponse([{"uid": "a", "gosnumber": " М123ММ00 ", "name": " Kia М123ММ00 ",
                       "customName": "В работе"}, {"uid": "missing-plate"}]),
        FakeResponse([
            {**common, "time": "2026-11-27T03:02:00+03:00", "speed": 0},
            {**common, "time": unix_ms}, {**common, "time": unix_ms - 1},
            {**common, "time": unix_ms + 300000}, {**common, "time": None},
            {**common, "time": unix_ms, "sat": 0}, {**common, "time": unix_ms, "lon": 181},
            {**common, "time": "2026-11-27T00:00:00"},
        ]),
    ])
    monkeypatch.setattr("zakaz.stels.aiohttp.ClientSession", lambda **kw: session)
    async with StelsClient("https://test.invalid/api/", "worker", "test") as client:
        assert await client.list_objects() == [
            StelsObject("a", "М123ММ00", "Kia М123ММ00", "В работе"), StelsObject("missing-plate", ""),
        ]
        assert await client.positions("a", START, START + timedelta(minutes=2)) == [
            point(0, 37), point(2, 37, True),
        ]
    assert session.closed
    url, kwargs = session.calls[-1]
    assert url == "https://test.invalid/api/getPositions"
    assert kwargs["params"] == {"uid": "a", "dateFrom": unix_ms, "dateTo": unix_ms + 120000}
    assert kwargs["headers"]["Authorization"] == "Basic d29ya2VyOnRlc3Q="
    assert not kwargs["allow_redirects"]


@pytest.mark.parametrize("url", ["http://test.invalid/api", "https://u:p@test.invalid/api",
                                 "https://test.invalid/api?secret=private"])
def test_client_requires_https_without_url_credentials(url):
    with pytest.raises(ValueError):
        StelsClient(url, "user", "password")


async def test_history_http_413_signals_smaller_window(monkeypatch):
    session = FakeSession([FakeResponse({}, 413)])
    monkeypatch.setattr("zakaz.stels.aiohttp.ClientSession", lambda **kw: session)
    async with StelsClient("https://test.invalid/api", "worker", "test") as client:
        with pytest.raises(StelsPayloadTooLarge, match="413"):
            await client.positions("uid", START, START + timedelta(hours=4))


@pytest.mark.parametrize("response", [FakeResponse({}, 302), FakeResponse([], 401), FakeResponse({"error": "private"})])
async def test_client_errors_do_not_return_provider_body(monkeypatch, response):
    session = FakeSession([response])
    monkeypatch.setattr("zakaz.stels.aiohttp.ClientSession", lambda **kw: session)
    async with StelsClient("https://test.invalid/api", "user", "password") as client:
        with pytest.raises(StelsError) as exc:
            await client.list_objects()
    assert "private" not in str(exc.value)
    assert len(session.calls) == 1 and session.closed


def test_distance_rejects_spikes_and_counts_across_replayed_window_boundary():
    a, b, c = point(0, 37), point(5, 37.01), point(10, 37.02)
    spike = point(6, 101)
    kilometers, cursor = track_distance([b, a, a])
    following, last = track_distance([c, spike, b, a], cursor)
    assert kilometers == pytest.approx(0.638, abs=0.001)
    assert kilometers + following == pytest.approx(1.276, abs=0.002)
    assert last == c
    assert track_distance([b, c], last) == (0, last)


def test_conflicting_times_bad_fixes_stopped_drift_and_outage():
    a, b, c = point(0, 37, True), point(5, 37.0001, True), point(140, 38)
    km, last = track_distance([a, point(3, 37.01), point(3, 37.02),
                               point(4, float("nan")), b, c])
    assert km == 0 and last == c
    assert track_distance([]) == (0, None)
    assert track_distance([], c) == (0, c)
