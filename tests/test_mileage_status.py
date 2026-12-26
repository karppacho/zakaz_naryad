from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from typer.testing import CliRunner

from zakaz import mileage_commands
from zakaz.cli import app
from zakaz.mileage_commands import _status
from zakaz.mileage_daily import MSK
from zakaz.mileage_day import DayTrack, day_bounds
from zakaz.mileage_fleet import (
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsIdentityRun,
    StelsRosterRun,
)
from zakaz.mileage_ledger import MileageLedger
from zakaz.one_c_search import OrderCandidate
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    ServiceMeta,
)


def test_daily_worker_runs_with_drivematics_configured_only_for_the_bot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZAKAZ_ONE_C_READ_ENABLED", raising=False)
    monkeypatch.setenv("ZAKAZ_DRIVEMATICS_DATABASE", str(tmp_path / "cars.db"))
    database = tmp_path / "stels.db"
    database.touch()
    client = MagicMock()
    monkeypatch.setattr(mileage_commands, "stels_client", lambda settings: client)
    run = AsyncMock(return_value=dict(vehicles=1, binding_review=0, stored=1, no_data=0, errors=0))
    monkeypatch.setattr(mileage_commands, "run_daily", run)
    result = CliRunner().invoke(app, ["mileage-daily", "--database", str(database)])
    assert result.exit_code == 0, result.output
    run.assert_awaited_once()


async def test_status_reports_lag_and_hides_odometer_from_an_old_binding(tmp_path):
    path = tmp_path / "pilot.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine)
    now = datetime.now(UTC)
    today = now.astimezone(MSK).date()
    plate = "А123ВС00"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
        async with sessions.begin() as session:
            session.add_all([
                MileageVehicle(plate=plate, since=today, checked_at=now, status="binding_review",
                               detail="Трекер заменён.", reading_km=76543, reading_at=now),
                MileageVehicle(plate="А456ВС00", since=today - timedelta(days=5),
                               checked_at=now, through=today - timedelta(days=3), status="partial"),
            ])
        lines = await _status(path, plate)
        assert lines == [f"{plate} · проверить привязку", "Трекер заменён."]
        summary = " ".join(await _status(path, None))
        assert "С актуальным подтверждением привязки: 0." in summary
        assert "Отстают: 0." in summary
    finally:
        await engine.dispose()


async def test_status_separates_current_binding_partial_version_and_legacy_tracks(tmp_path):
    path = tmp_path / "pilot.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine)
    now = datetime.now(UTC) - timedelta(minutes=1)
    day = now.astimezone(MSK).date() - timedelta(days=1)
    start, end = day_bounds(day)
    verified_since = start + timedelta(hours=10)
    identity_checked = now - timedelta(days=1)
    identity_due = identity_checked + timedelta(days=7)

    def to_ms(moment):
        return int(moment.timestamp() * 1000)

    plate, other = "А123ВС00", "А456ВС00"
    stamp = (start - timedelta(days=40)).astimezone(MSK).strftime("%d.%m.%Y %H:%M:%S")
    order = OrderCandidate("reference", stamp, plate, 10000)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
        async with sessions.begin() as session:
            session.add_all([
                CurrentFleetVehicleRow(code="car", registration=plate, model="Test", plate=plate),
                FleetOrderRow(plate=plate, number=order.number, order_date=stamp,
                              summary=TypeAdapter(OrderCandidate).dump_json(order).decode()),
                MileageVehicle(plate=plate, uid="tracker", vehicle_code="car", since=day,
                               checked_at=now, through=day, status="partial",
                               reading_km=10000, reading_at=start - timedelta(days=40), gps_km=500),
                MileageVehicle(plate=other, uid="unverified", vehicle_code="other", since=day,
                               checked_at=now, through=day, status="partial"),
                StelsBindingEvidence(plate=plate, seen_at=now, verified_at=now, verified_since=verified_since),
                StelsRosterRun(id=1, checked_at=now, unregistered_uids=[]),
                StelsIdentityCache(plate=plate, uid="tracker", vehicle_code="car", vin="XTA219010N1234567",
                                   source="stels_vin_suffix", fingerprint="fixture",
                                   first_confirmed_at=identity_checked, last_confirmed_at=identity_checked,
                                   check_due_at=identity_due),
                StelsIdentityRun(id=1, checked_at=now, last_full_check_at=identity_checked, check_due_at=identity_due),
            ])
        ledger = MileageLedger(sessions)
        await ledger.save_day(plate, "tracker", DayTrack(day, ((to_ms(start), to_ms(end), 500),),
                              2, start, end, "complete"), checked_at=now)
        points = ((to_ms(start), to_ms(verified_since), 200),
                  (to_ms(verified_since), to_ms(verified_since + timedelta(hours=1)), 40))
        partial = DayTrack(day, points, 3, start, verified_since + timedelta(hours=1), "partial")
        await ledger.save_day(plate, "tracker", partial, checked_at=now, binding_since=verified_since)
        listed = " ".join(await _status(path, None))
        assert "Допущено к сбору последним решением: 2." in listed
        assert "С актуальным подтверждением привязки: 1." in listed
        assert f"Последняя полная проверка VIN для СТЕЛС прошла {mileage_commands._stamp(identity_checked)}." in listed
        report = " ".join(await _status(path, plate))
        assert ("Авто-сопоставление подтверждалось по госномеру из СТЕЛС и однозначному окончанию VIN из документов 1С."
                in report)
        assert f"Следующая недельная проверка запланирована на {mileage_commands._stamp(identity_due)}." in report
        assert "Исторические треки старой схемы: 1 суток" in report
        assert "По доступным GPS-сегментам: +40.0 км" in report
        assert "500" not in report and "Расчётный пробег:" not in report
        assert "актуальная GPS-привязка не подтверждена" in " ".join(await _status(path, other))
        async with sessions.begin() as session:
            vehicle = await session.get(MileageVehicle, plate)
            vehicle.status = "binding_review"
            identity = await session.get(StelsIdentityCache, (plate, "tracker", "car"))
            identity.paused_at = now
            identity.check_due_at = now
            identity.pause_reason = "Изменилась карточка 1С"
        paused = " ".join(await _status(path, plate))
        assert f"Срок недельной проверки наступил {mileage_commands._stamp(now)}." in paused
        assert "Изменилась карточка 1С." in paused
        assert "Исторические треки старой схемы: 1 суток" in paused
        assert "По доступным GPS-сегментам" not in paused
    finally:
        await engine.dispose()


async def test_operator_cli_requires_explicit_database_date_and_basis(tmp_path, monkeypatch):
    from asyncio import to_thread

    path = tmp_path / "pilot.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    session_maker = async_sessionmaker(engine)
    monkeypatch.setattr(mileage_commands, "stels_client", lambda _: None)
    moment = datetime.now(UTC) - timedelta(minutes=5)
    timestamp = moment.isoformat()
    plate = "А123ВС00"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
        async with session_maker.begin() as s:
            s.add(CurrentFleetVehicleRow(code="car", registration=plate, model="Test", plate=plate))
        runner = CliRunner()
        args = ["mileage-confirm-binding", plate, "tracker", "--card", "car", "--effective-at", timestamp, "--basis", "Акт №3"]
        assert (await to_thread(runner.invoke, app, args)).exit_code != 0
        result = await to_thread(runner.invoke, app, [*args, "--database", str(path)])
        assert result.exit_code == 0, result.output
        assert "Подтверждение установки сохранено" in result.output
        async with session_maker() as s:
            row = await s.get(StelsBindingPeriod, (plate, moment.replace(tzinfo=None)))
            assert row.uid == "tracker" and row.basis == "Акт №3"
            assert (await s.get(MileageVehicle, plate)).status == "pending"
    finally:
        await engine.dispose()
