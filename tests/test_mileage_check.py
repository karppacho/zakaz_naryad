from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from typer.testing import CliRunner

from zakaz import mileage_check as check
from zakaz.cli import app
from zakaz.maintenance_source import MileageReading, ReadingHistory
from zakaz.mileage_day import DayTrack, day_bounds
from zakaz.mileage_fleet import (
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsRosterRun,
)
from zakaz.mileage_ledger import MileageLedger
from zakaz.stels import GpsPoint, StelsObject
from zakaz.storage import CURRENT_FLEET_CATALOGUE, Base, CurrentFleetVehicleRow, ServiceMeta

PLATE = "А123ВС00"
START = datetime(2026, 10, 10, 7, tzinfo=UTC)


class FakeStels:
    def __init__(self, points):
        self.points = points
        self.calls = []
        self.objects = [StelsObject('u1', PLATE, PLATE)]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *unused):
        pass

    async def list_objects(self):
        return self.objects

    async def positions(self, uid, start, end):
        self.calls.append((uid, start, end))
        return [p for p in self.points if start <= p.time <= end]


def fix(offset, lon):
    return GpsPoint(START + timedelta(minutes=offset), 55, lon)


def test_stels_only_without_telegram_or_database(monkeypatch):
    client = FakeStels([fix(0, 37), fix(1, 37.01)])
    monkeypatch.setattr(check, "stels_client", lambda _: client)
    monkeypatch.setattr(check, "readonly_sessions", lambda *a: pytest.fail("Database opened"))
    result = CliRunner().invoke(app, ["mileage-check", PLATE, "--stels-only",
                                     "--from", "2026-10-10T10:00", "--to", "2026-10-10T10:01"])
    assert result.exit_code == 0, result.output
    assert "Пробег по GPS: 0.64 км" in result.output
    assert "Первая: 10.10.2026 10:00:00 МСК" in result.output
    assert "37.01" not in result.output
    assert client.calls == [("u1", START, START + timedelta(minutes=1))]


async def test_compare_uses_readonly_ledger_and_strict_1c_card(tmp_path, monkeypatch):
    path = tmp_path / "fleet.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine)
    now = datetime.now(UTC) - timedelta(minutes=1)
    day = now.astimezone(check.MOSCOW).date() - timedelta(days=1)
    start, _ = day_bounds(day)
    stop = start + timedelta(minutes=5)
    first, second = MileageReading("one", start, start, 5000, False, ()), MileageReading("two", stop, stop, 5002, False, ())
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
            await conn.execute(text("create table sample (value int)"))
        async with sessions.begin() as session:
            session.add_all([
                CurrentFleetVehicleRow(code="car", registration=PLATE, model="Test", plate=PLATE),
                MileageVehicle(plate=PLATE, vehicle_code="car", uid="u1", checked_at=now,
                               since=day, through=day, status="tracked"),
                StelsBindingEvidence(plate=PLATE, seen_at=now, verified_at=now, verified_since=start),
                StelsRosterRun(id=1, checked_at=now, unregistered_uids=[]),
            ])
        track = DayTrack(day, ((int(start.timestamp() * 1000), int(stop.timestamp() * 1000), .64),),
                         2, start, stop, "partial")
        await MileageLedger(sessions).save_day(PLATE, "u1", track, checked_at=now, binding_since=start)
    finally:
        await engine.dispose()

    async def load(sessions, *, now, vehicle_codes):
        assert vehicle_codes == {PLATE: "car"}
        assert now == stop
        async with sessions() as session:
            assert await session.scalar(text("select count(*) from sample")) == 0
            with pytest.raises(DBAPIError, match="readonly"):
                await session.execute(text("insert into sample values (1)"))
        return {PLATE: ReadingHistory((first, second), ())}

    monkeypatch.setattr(check, "load_mileage_readings", load)
    monkeypatch.setattr(check, "stels_client", lambda _: pytest.fail("Network opened for a stored report"))
    report = await check._run(PLATE, None, stop.isoformat(), True, False, path)
    assert "Начальная отметка 1С: 5000 км" in report
    assert "Конечная отметка 1С: 5002 км" in report
    assert "Расчётный одометр: 5000.64 км" in report
    assert "Разница (GPS минус 1С): -1.36 км" in report

    try:
        async with sessions.begin() as s:
            vehicle = await s.get(MileageVehicle, PLATE)
            vehicle.status = "binding_review"
            s.add(StelsBindingPeriod(plate=PLATE, vehicle_code="c ar", uid="u1", valid_from=start,
                                     valid_to=stop, basis="Прежняя установка"))
        historical = await check._run(PLATE, None, stop.isoformat(), True, False, path)
        assert "Исторический период связи" in historical
        assert "Разница (GPS минус 1С): -1.36 км" in historical
        first = MileageReading("one", start - timedelta(days=1), start, 5000, True, ())
        undated = await check._run(PLATE, None, stop.isoformat(), True, False, path)
        assert "нужно точное время" in undated
        assert "Разница (GPS минус 1С)" not in undated
        from zakaz.mileage_fleet import AUTO_IDENTITY_BASIS

        async with sessions.begin() as s:
            (await s.get(StelsBindingPeriod, (PLATE, start))).basis = AUTO_IDENTITY_BASIS
        disputed = await check._run(PLATE, None, stop.isoformat(), True, False, path)
        assert check.GPS_BINDING_ISSUE in disputed and "Расчётный одометр" not in disputed
    finally:
        await engine.dispose()


async def test_live_limit_is_checked_before_network_and_disputed_uid_gets_no_positions(monkeypatch):
    monkeypatch.setattr(check, "stels_client", lambda _: pytest.fail("Network opened for an unbounded interval"))
    with pytest.raises(ValueError, match="двух суток"):
        await check._run(PLATE, "2026-10-10", "2026-10-20", False, True, None)
    client = FakeStels([fix(0, 37), fix(5, 37.01)])
    client.objects = [StelsObject("u1", PLATE, "А765ВС00")]
    with pytest.raises(ValueError, match="связи госномера"):
        await check.mileage_report(client, PLATE, check.MileagePeriod(START, START + timedelta(hours=5)))
    assert not client.calls


@pytest.mark.parametrize("points, expected", [
    ([], "нет пригодных GPS-точек"),
    ([fix(2, 37)], "Нет двух точек"),
    ([fix(2, 37), fix(240, 38)], "Нет двух точек"),
])
async def test_incomplete_track_does_not_report_zero_mileage(points, expected):
    report = await check.mileage_report(
        FakeStels(points), PLATE, check.MileagePeriod(START, START + timedelta(days=1)),
    )
    assert expected in report
    assert "Пробег по GPS:" not in report


async def test_day_boundary_counted_once_and_missing_db_not_created(tmp_path):
    client = FakeStels([fix(1439, 37), fix(1440, 37.01), fix(1441, 37.02)])
    report = await check.mileage_report(client, PLATE, check.MileagePeriod(START, START + timedelta(days=2)))
    assert len(client.calls) == 2
    assert "GPS-точек: 3" in report and "Пробег по GPS: 1.28 км" in report
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(ValueError, match="не найдена"):
        async with check.readonly_sessions(missing, "sqlite+aiosqlite:///unused.sqlite"):
            pytest.fail("Opened missing file")
    assert not missing.exists()
