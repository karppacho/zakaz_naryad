from datetime import UTC, datetime, timedelta

import pytest
from pydantic import TypeAdapter
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.maintenance_monitor import match_objects, open_tracking_store, sync_mileage
from zakaz.mileage_check import readonly_sessions
from zakaz.mileage_fleet import (
    MileageVehicle,
    StelsBindingEvidence,
    StelsIdentityCache,
    StelsRosterRun,
)
from zakaz.one_c_search import OrderCandidate
from zakaz.stels import GpsPoint, StelsObject, track_distance
from zakaz.stels_identity import build_identity_profiles
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    ServiceMeta,
)

PLATE = "А123ВС00"
START = datetime(2026, 11, 25, 10, tzinfo=UTC)


def row(number, stamp, km):
    order = OrderCandidate(number, stamp, PLATE, km)
    return FleetOrderRow(plate=PLATE, number=number, order_date=stamp,
                         summary=TypeAdapter(OrderCandidate).dump_json(order).decode())


def test_both_uid_and_plate_must_be_unambiguous():
    assert match_objects([StelsObject("1", PLATE), StelsObject("1", "B456BC00")]) == {}
    assert match_objects([StelsObject("1", PLATE), StelsObject("2", "A123BC00")]) == {}
    assert match_objects([StelsObject("1", PLATE), StelsObject("1", "A123BC00")]) == {PLATE: "1"}


@pytest.mark.parametrize("case", ["legacy", "full_after_legacy", "interrupted", "proved"])
async def test_sync_must_not_backdate_newly_verified_suffix(tmp_path, case):
    from zakaz.fleet_store import HistoryStore
    from zakaz.mileage_fleet import (
        AUTO_IDENTITY_BASIS,
        SUFFIX_BASIS,
        StelsBindingPeriod,
        StelsIdentityRun,
    )
    from zakaz.one_c_search import FleetVehicle

    path = tmp_path / "source.db"
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(path)))
    fixture = async_sessionmaker(engine)
    vin = "XTA219010N1234567"
    full = case == "full_after_legacy"
    tracker = StelsObject("device", vin if full else "VIN234567", PLATE)

    class Stels:
        calls = []

        async def list_objects(self):
            return [tracker]

        async def positions(self, uid, start, until):
            self.calls.append(uid)
            return []

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        for base in ("Alpha", "Beta", "Gamma"):
            car = FleetVehicle("car", PLATE, "Test", "1111111111", vin)
            await HistoryStore(fixture).replace_current_fleet((car,), started_at=START, base=base)
        async with fixture.begin() as session:
            order = row("1", "25.11.2026 13:00:00", 10000)
            order.vehicle_code = "car"
            if case == "interrupted":
                session.add(StelsIdentityRun(id=1, checked_at=START + timedelta(minutes=1)))
            session.add_all([
                order, MileageVehicle(plate=PLATE, vehicle_code="car", uid="device", since=START.date(),
                                      checked_at=START, status="partial"),
                StelsBindingEvidence(plate=PLATE, seen_at=START, verified_at=START, verified_since=START),
                StelsRosterRun(id=1, checked_at=START, unregistered_uids=[]),
                StelsBindingPeriod(plate=PLATE, uid="device", vehicle_code="car", valid_from=START,
                                   basis=SUFFIX_BASIS if case in {"proved", "interrupted"} else AUTO_IDENTITY_BASIS),
                StelsIdentityCache(plate=PLATE, uid="device", vehicle_code="c ar", vin=vin,
                                   source="stels_full_vin" if full else "stels_vin_suffix",
                                   first_confirmed_at=START, last_confirmed_at=START,
                                   fingerprint=build_identity_profiles([tracker])["device"].fingerprint,
                                   check_due_at=START + timedelta(days=7)),
            ])
        async with readonly_sessions(path, "sqlite://") as source:
            async with open_tracking_store(tmp_path / "state.db", path) as store:
                await sync_mileage(source, store, Stels(), START + timedelta(minutes=5))
                assert Stels.calls == (["device"] if case == "proved" else [])
    finally:
        await engine.dispose()


@pytest.mark.parametrize("auto_match", [False, True])
async def test_readonly_history_and_incremental_mileage_with_rebase(tmp_path, auto_match):
    history_path, state_path = tmp_path / "history.db", tmp_path / "state.db"
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(history_path)))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
    fixture = async_sessionmaker(engine)
    points = [GpsPoint(START + timedelta(minutes=i), 55.70, 37.50 + i * 0.001) for i in range(6)]
    end = points[-1].time
    vin = "XTA219010N1234567"
    check_due = START + timedelta(days=7)

    class Stels:
        calls = []
        name = PLATE
        registration = vin if auto_match else "A123BC00"
        extra_objects = ()

        async def list_objects(self):
            return [StelsObject("device", self.registration, self.name), *self.extra_objects]

        async def positions(self, uid, start, until):
            self.calls.append((uid, start, until))
            return [p for p in points if start <= p.time <= until]

    client = Stels()
    try:
        async with fixture.begin() as session:
            session.add_all([
                row("1", "25.11.2026 13:00:00", 10000),
                CurrentFleetVehicleRow(code="car", registration=PLATE, model="Test", plate=PLATE),
                MileageVehicle(plate=PLATE, vehicle_code="car", uid="device", since=START.date(),
                               checked_at=START, status="partial"),
                StelsBindingEvidence(plate=PLATE, seen_at=START, verified_at=START, verified_since=START),
                StelsRosterRun(id=1, checked_at=START, unregistered_uids=[]),
            ])
            if auto_match:
                profile = build_identity_profiles(await client.list_objects())["device"]
                session.add(StelsIdentityCache(
                    plate=PLATE, uid="device", vehicle_code="car", vin=vin, source="stels_full_vin",
                    fingerprint=profile.fingerprint, first_confirmed_at=START, last_confirmed_at=START,
                    check_due_at=check_due,
                ))
        async with readonly_sessions(history_path, "sqlite://") as source:
            async with open_tracking_store(state_path, history_path) as store:
                mapped, rows, errors = await sync_mileage(source, store, client, points[2].time)
                assert (mapped, errors, rows[0].anchor_km) == (1, 0, 10000)
                assert client.calls == [("device", START, points[2].time)]
            async with open_tracking_store(state_path, history_path) as store:
                _, rows, _ = await sync_mileage(source, store, client, end)
                assert rows[0].distance_km == pytest.approx(track_distance(points)[0])
                await sync_mileage(source, store, client, end)
                assert len(client.calls) == 2
                async with fixture.begin() as session:
                    session.add(row("2", "25.11.2026 13:03:00", 10001))
                _, rows, _ = await sync_mileage(source, store, client, end)
                assert (rows[0].anchor_km, rows[0].point_at) == (10001, end)
                assert rows[0].distance_km == pytest.approx(track_distance(points[3:])[0])
                calls_before = list(client.calls)
                if auto_match:
                    later = end + timedelta(minutes=1)
                    assert await sync_mileage(source, store, client, later, checked_at=check_due) == (0, [], 0)
                    assert client.calls == calls_before
                    async with fixture.begin() as session:
                        cached = await session.get(StelsIdentityCache, (PLATE, "device", "car"))
                        cached.paused_at = end
                        cached.pause_reason = "В реестре появился госномер"
                        session.add(StelsIdentityCache(
                            plate=PLATE, uid="old-device", vehicle_code="old-car", vin="XTA219010N1234568",
                            source="stels_full_vin", fingerprint="other", first_confirmed_at=START,
                            last_confirmed_at=end, check_due_at=check_due,
                        ))
                    assert await sync_mileage(source, store, client, later) == (0, [], 0)
                    assert client.calls == calls_before
                    client.registration = PLATE
                    assert (await sync_mileage(source, store, client, end, checked_at=check_due))[0] == 1
                    client.extra_objects = (StelsObject("device", "XTA219010N1234568", PLATE),)
                    assert await sync_mileage(source, store, client, later) == (0, [], 0)
                    assert client.calls == calls_before
                    client.extra_objects = ()
                client.name = "В456ВС00"
                assert await sync_mileage(source, store, client, end) == (0, [], 0)
                assert client.calls == calls_before
            with pytest.raises(ValueError, match="отдельный файл"):
                async with open_tracking_store(history_path, history_path):
                    pytest.fail("opened 1C database for state")
    finally:
        await engine.dispose()
