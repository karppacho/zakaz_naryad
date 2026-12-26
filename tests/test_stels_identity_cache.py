import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz import mileage_daily
from zakaz import stels_identity_cache as cache
from zakaz.config import Settings
from zakaz.mileage_fleet import (
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsIdentityRun,
    StelsRosterRun,
    _utc,
    current_gps_start,
)
from zakaz.stels import StelsError, StelsObject
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    ServiceMeta,
    VehicleHistoryRow,
)

NOW = datetime(2026, 12, 3, 10, 15, 30, tzinfo=UTC)
DAY = timedelta(days=1)
PLATE, OTHER_PLATE = "А123ВС001", "Х456УР000"
VIN = "XTA219010N1234567"
TRACKER = StelsObject("tracker-1", "VIN234567", f"Автомобиль {PLATE}")
OTHER = StelsObject("tracker-2", OTHER_PLATE, OTHER_PLATE)
FLEET = {PLATE: ["001"]}


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'identities.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def add_order(sessions, *, plate=PLATE, vin=VIN, code=None, number="1"):
    async with sessions.begin() as session:
        if await session.get(VehicleHistoryRow, plate) is None:
            session.add(VehicleHistoryRow(plate=plate, checked_at=NOW))
        session.add(FleetOrderRow(plate=plate, number=number, order_date="2026-10-10",
                                  summary="{}", vin=vin, vehicle_code=code))


async def latest(sessions):
    async with sessions() as session:
        return await cache.load_stels_identity_metadata(session, PLATE)


def count_full_checks(monkeypatch):
    calls = []
    load = cache._load_order_evidence

    async def counted(session):
        calls.append(True)
        return await load(session)

    monkeypatch.setattr(cache, "_load_order_evidence", counted)
    return calls


async def test_quick_reuse_exact_weekly_deadline_and_skipped_cycles(sessions, monkeypatch):
    calls = count_full_checks(monkeypatch)
    await add_order(sessions)
    first = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    assert first.mapped == {PLATE: TRACKER.uid}
    assert first.vehicle_codes == {PLATE: "001"}
    row = await latest(sessions)
    assert row.source == "stels_vin_suffix" and row.vin == VIN
    assert _utc(row.first_confirmed_at) == _utc(row.last_confirmed_at) == NOW
    assert _utc(row.check_due_at) == NOW + 7 * DAY

    async with sessions.begin() as session:
        session.add(MileageVehicle(plate=PLATE, uid=TRACKER.uid, vehicle_code="001",
                                   since=NOW.date(), checked_at=NOW, status="tracked"))
    almost_due = NOW + 7 * DAY - timedelta(microseconds=1)
    reused = await cache.resolve_stels_identity_cache(sessions, [OTHER, TRACKER], FLEET, almost_due)
    assert reused.mapped == first.mapped and len(calls) == 1
    assert _utc((await latest(sessions)).last_confirmed_at) == NOW

    for renewed_at in (NOW + 7 * DAY, NOW + 17 * DAY):
        renewed = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, renewed_at)
        row = await latest(sessions)
        assert renewed.mapped == first.mapped
        assert _utc(row.first_confirmed_at) == NOW
        assert _utc(row.last_confirmed_at) == renewed_at
        assert _utc(row.check_due_at) == renewed_at + 7 * DAY
    assert len(calls) == 3


async def test_disappearance_and_failed_registry_preserve_evidence_and_resume(sessions):
    await add_order(sessions)
    first = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    with pytest.raises(StelsError):
        await cache.resolve_stels_identity_cache(sessions, [], FLEET, NOW + DAY)
    async with sessions() as session:
        state = await cache.load_stels_identity_run(session)
        assert _utc(state.checked_at) == NOW
    assert (await latest(sessions)).paused_at is None

    for day in (2, 3):
        missing = await cache.resolve_stels_identity_cache(sessions, [OTHER], FLEET, NOW + day * DAY)
        row = await latest(sessions)
        assert missing.mapped == {} and missing.blocked == {PLATE}
        assert missing.details == {PLATE: cache.UID_MISSING}
        assert _utc(row.paused_at) == NOW + 2 * DAY
        assert _utc(row.last_confirmed_at) == NOW
    renewed = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW + 4 * DAY)
    row = await latest(sessions)
    assert renewed.mapped == first.mapped and renewed.blocked == set()
    assert row.paused_at is None and _utc(row.first_confirmed_at) == NOW
    assert _utc(row.check_due_at) == NOW + 11 * DAY


async def test_interrupted_daily_run_closes_previous_period_and_restarts_at_new_confirmation(sessions, monkeypatch):
    await add_order(sessions)
    async with sessions.begin() as session:
        session.add(CurrentFleetVehicleRow(code="001", registration=PLATE, model="Test", plate=PLATE))

    class Registry:
        objects = [TRACKER]

        async def list_objects(self):
            return self.objects

    async def readings(*args, **kwargs):
        if client.objects == [OTHER]:
            raise RuntimeError("daily run interrupted after registry read")
        return {}

    async def assert_gps(at, expected):
        async with sessions() as session:
            vehicle = await session.get(MileageVehicle, PLATE)
            evidence = await session.get(StelsBindingEvidence, PLATE)
            roster = await session.get(StelsRosterRun, 1)
            assert current_gps_start(vehicle, evidence, roster, at) == expected

    client = Registry()
    monkeypatch.setattr(mileage_daily, "load_mileage_readings", readings)
    await mileage_daily.run_daily(sessions, client, now=NOW, concurrency=1)
    last_good = NOW + timedelta(hours=2)
    await mileage_daily.run_daily(sessions, client, now=last_good, concurrency=1)
    failed = NOW + DAY
    await assert_gps(failed, NOW)
    client.objects = []
    with pytest.raises(StelsError):
        await mileage_daily.run_daily(sessions, client, now=failed, concurrency=1)
    await assert_gps(failed, NOW)

    client.objects = [OTHER]
    with pytest.raises(RuntimeError, match="interrupted after registry read"):
        await mileage_daily.run_daily(sessions, client, now=failed, concurrency=1)
    await assert_gps(failed, None)
    async with sessions() as session:
        roster = await session.get(StelsRosterRun, 1)
        evidence = await session.get(StelsBindingEvidence, PLATE)
        assert _utc(roster.checked_at) == last_good
        assert evidence.verified_at is None and evidence.verified_since is None

    client.objects = [TRACKER]
    resumed = failed + timedelta(hours=3)
    await mileage_daily.run_daily(sessions, client, now=resumed, concurrency=1)
    await assert_gps(resumed, resumed)
    async with sessions() as session:
        periods = (await session.scalars(select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from))).all()
        assert len(periods) == 2
        assert _utc(periods[0].valid_from) == NOW
        assert _utc(periods[0].valid_to) == last_good
        assert _utc(periods[1].valid_from) == resumed and periods[1].valid_to is None
        assert all((period.uid, period.vehicle_code) == (TRACKER.uid, "001") for period in periods)


async def test_weekly_order_conflict_pauses_and_negative_attempt_does_not_repeat_daily(sessions, monkeypatch):
    calls = count_full_checks(monkeypatch)
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    await add_order(sessions, vin=None, code="002", number="2")
    for days in (7, 8, 13):
        result = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW + days * DAY)
        assert result.mapped == {} and result.blocked == {PLATE}
    row = await latest(sessions)
    assert _utc(row.paused_at) == NOW + 7 * DAY
    assert _utc(row.first_confirmed_at) == _utc(row.last_confirmed_at) == NOW
    assert len(calls) == 2


async def test_negative_candidates_retry_weekly_and_unrelated_registry_changes_do_not_reload_orders(sessions, monkeypatch):
    calls = count_full_checks(monkeypatch)
    first = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    assert first.mapped == {} and first.blocked == set()
    assert await latest(sessions) is None
    await add_order(sessions)
    fast = await cache.resolve_stels_identity_cache(sessions, [TRACKER, OTHER], FLEET, NOW + DAY)
    assert fast.mapped == {} and len(calls) == 1
    later = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW + 7 * DAY)
    assert later.mapped == {PLATE: TRACKER.uid} and len(calls) == 2


async def record_period(sessions, *, uid=TRACKER.uid, code="001", start=NOW, checked=NOW):
    async with sessions.begin() as session:
        session.add(MileageVehicle(plate=PLATE, uid=uid, vehicle_code=code,
                                   since=NOW.date(), checked_at=checked, status="tracked"))
        session.add(StelsBindingEvidence(plate=PLATE, seen_at=checked, verified_at=checked, verified_since=start))
        session.add(StelsBindingPeriod(plate=PLATE, uid=uid, vehicle_code=code, valid_from=start,
                                       basis="Verified installation"))


@pytest.mark.parametrize("spaced", ["1 937", "1\u00a0937", "1\u202f937"])
async def test_daily_upgrades_existing_grouped_code_without_moving_or_duplicating_it(sessions, spaced):
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle

    await add_order(sessions, code=spaced)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], {PLATE: [spaced]}, NOW)
    await record_period(sessions, code=spaced)
    async with sessions.begin() as s:
        (await s.get(StelsBindingPeriod, (PLATE, NOW))).basis = mileage_daily.AUTO_IDENTITY_BASIS
    for base in ("Alpha", "Beta", "Gamma"):
        car = FleetVehicle("1937", PLATE, "A", "1111111111", VIN)
        await HistoryStore(sessions).replace_current_fleet((car,), started_at=NOW, base=base)

    class Registry:
        async def list_objects(self):
            return [TRACKER]

    start = NOW + timedelta(hours=1)
    for stamp in (start, start, start + timedelta(hours=1)):
        stats = await mileage_daily.run_daily(sessions, Registry(), now=stamp)
        assert stats["vehicles"] == 1 and not stats["binding_review"]
    async with sessions() as s:
        assert (await s.get(MileageVehicle, PLATE)).vehicle_code == spaced
        identities = await cache.load_stels_identity_metadata_for_fleet(s)
        assert list(identities) == [(PLATE, TRACKER.uid, spaced)]
        assert next(iter(identities.values())).paused_at is None
        periods = list(await s.scalars(select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from)))
        assert len(periods) == 2 and _utc(periods[0].valid_to) == NOW
        assert _utc(periods[1].valid_from) == start and periods[1].basis == mileage_daily.SUFFIX_BASIS
        assert periods[1].valid_to is None


async def test_two_cache_keys_differing_only_in_grouping_are_not_merged(sessions):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    await record_period(sessions)
    async with sessions.begin() as s:
        s.add(StelsIdentityCache(plate=PLATE, uid=TRACKER.uid, vehicle_code="0 01", vin=VIN,
                                 source="stels_vin_suffix", fingerprint="different", first_confirmed_at=NOW,
                                 last_confirmed_at=NOW, check_due_at=NOW + 7 * DAY))
    result = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW + DAY)
    assert not result.mapped and result.blocked == {PLATE}
    async with sessions() as s:
        assert len(await cache.load_stels_identity_metadata_for_fleet(s)) == 2
        assert (await s.get(StelsBindingEvidence, PLATE)).verified_since is None


async def test_two_cached_trackers_only_the_contested_one_pauses_and_restarts(sessions, monkeypatch):
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle

    other_vin = "XTA219010N1998765"
    await add_order(sessions)
    await add_order(sessions, plate=OTHER_PLATE, vin=other_vin, number="2")
    cars = (FleetVehicle("001", PLATE, "A", "1111111111", VIN),
            FleetVehicle("002", OTHER_PLATE, "B", "2222222222", other_vin))
    store = HistoryStore(sessions)
    for base in ("Alpha", "Beta", "Gamma"):
        await store.replace_current_fleet(cars, started_at=NOW, base=base)

    class Registry:
        objects = [TRACKER, replace(OTHER, plate="998765")]

        async def list_objects(self):
            return self.objects

    async def readings(*args, **kwargs):
        return {}

    monkeypatch.setattr(mileage_daily, "load_mileage_readings", readings)
    client = Registry()
    step = timedelta(hours=1)
    await mileage_daily.run_daily(sessions, client, now=NOW)
    disputed = FleetVehicle("003", "Х001АХ00", "C", "3333333333", "ХTA219010N2234567")
    await store.replace_current_fleet((*cars, disputed), started_at=NOW + step, base="Gamma")
    await mileage_daily.run_daily(sessions, client, now=NOW + step)
    assert _utc((await latest(sessions)).paused_at) == NOW + step
    async with sessions() as session:
        assert (await session.get(StelsBindingEvidence, PLATE)).verified_since is None
        assert _utc((await session.get(StelsBindingEvidence, OTHER_PLATE)).verified_since) == NOW
    await store.replace_current_fleet(cars, started_at=NOW + 2 * step, base="Gamma")
    await mileage_daily.run_daily(sessions, client, now=NOW + 2 * step)
    assert (await latest(sessions)).paused_at is None
    async with sessions() as session:
        assert _utc((await session.get(StelsBindingEvidence, PLATE)).verified_since) == NOW + 2 * step
        assert _utc((await session.get(StelsBindingEvidence, OTHER_PLATE)).verified_since) == NOW
        assert (await session.get(StelsBindingPeriod, (PLATE, NOW + 2 * step))).basis == mileage_daily.SUFFIX_BASIS
    # The conflict above is a real break. The next two changes only alter
    # how the same device, plate, full VIN and card are verified.
    from zakaz.stels_observation import last_observations

    for offset, obj, basis in ((3, replace(TRACKER, plate=PLATE), mileage_daily.ROSTER_BASIS),
                               (4, TRACKER, mileage_daily.SUFFIX_BASIS)):
        client.objects[0] = obj
        await mileage_daily.run_daily(sessions, client, now=NOW + offset * step)
        async with sessions() as session:
            assert _utc((await session.get(StelsBindingEvidence, PLATE)).verified_since) == NOW + 2 * step
            seen = (await last_observations(session))[PLATE]
            assert seen.basis == basis and seen.vin == VIN and seen.checked_at == NOW + offset * step


async def test_duplicate_uid_cannot_supply_a_cached_suffix(sessions):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    resolved = await cache.resolve_stels_identity_cache(sessions, [TRACKER, TRACKER], FLEET, NOW + DAY)
    assert not resolved.mapped and PLATE in resolved.blocked
    assert (await latest(sessions)).paused_at is not None


@pytest.mark.parametrize(("uid", "code", "checked"), [
    ("new-uid", "002", NOW),
    (TRACKER.uid, "001", NOW + 2 * DAY),
])
async def test_disappearance_does_not_close_a_different_or_newer_installation(sessions, uid, code, checked):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    await record_period(sessions, uid=uid, code=code, checked=checked)
    await cache.resolve_stels_identity_cache(sessions, [OTHER], FLEET, NOW + DAY)
    async with sessions() as session:
        row = await session.get(StelsBindingPeriod, (PLATE, NOW))
        evidence = await session.get(StelsBindingEvidence, PLATE)
        assert row.valid_to is None
        assert _utc(evidence.verified_at) == checked
        assert _utc(evidence.verified_since) == NOW


async def test_agreeing_official_plate_is_allowed_but_conflicting_official_plate_is_blocked(sessions):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    await record_period(sessions)
    official = replace(TRACKER, plate=PLATE)
    direct = await cache.resolve_stels_identity_cache(sessions, [official], FLEET, NOW + DAY)
    assert direct.mapped == {} and direct.blocked == set()
    assert (await latest(sessions)).pause_reason == cache.OFFICIAL_PLATE
    async with sessions() as session:
        assert (await session.get(StelsBindingPeriod, (PLATE, NOW))).valid_to is None
        assert _utc((await session.get(StelsBindingEvidence, PLATE)).verified_at) == NOW

    conflict = replace(TRACKER, plate="VIN000000")
    denied = await cache.resolve_stels_identity_cache(sessions, [official, conflict], FLEET, NOW + 2 * DAY)
    assert denied.mapped == {} and denied.blocked == {PLATE}
    assert (await latest(sessions)).pause_reason == cache.EVIDENCE_CHANGED
    async with sessions() as session:
        assert _utc((await session.get(StelsBindingPeriod, (PLATE, NOW))).valid_to) == NOW
        assert (await session.get(StelsBindingEvidence, PLATE)).verified_at is None


async def test_previous_vehicle_pair_survives_uid_and_card_changes(sessions):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    async with sessions.begin() as session:
        session.add(MileageVehicle(plate=PLATE, uid=TRACKER.uid, vehicle_code="001",
                                   since=NOW.date(), checked_at=NOW, status="current"))
    replacement = replace(TRACKER, uid="new-tracker")
    for objects, fleet, days in (([replacement], FLEET, 1), ([TRACKER], {PLATE: ["002"]}, 2)):
        held = await cache.resolve_stels_identity_cache(sessions, objects, fleet, NOW + days * DAY)
        assert held.mapped == {} and held.blocked == {PLATE}
    async with sessions() as session:
        vehicle = await session.get(MileageVehicle, PLATE)
        rows = (await session.scalars(select(StelsIdentityCache))).all()
        assert (vehicle.uid, vehicle.vehicle_code) == (TRACKER.uid, "001")
        assert [(row.uid, row.vehicle_code) for row in rows] == [(TRACKER.uid, "001")]
    resumed = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW + 3 * DAY)
    assert resumed.mapped == {PLATE: TRACKER.uid}


@pytest.mark.parametrize(("plate", "uid", "code"), [
    (OTHER_PLATE, TRACKER.uid, "002"), (OTHER_PLATE, "other-tracker", "001"), (PLATE, None, "001"),
    (OTHER_PLATE, "other-tracker", "0 01"),
])
async def test_existing_owner_or_manually_released_card_excludes_auto_proposal(sessions, plate, uid, code):
    await add_order(sessions)
    async with sessions.begin() as session:
        session.add(MileageVehicle(plate=plate, uid=uid, vehicle_code=code,
                                   since=NOW.date(), checked_at=NOW, status="pending"))
    denied = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    assert denied.mapped == {} and await latest(sessions) is None
    async with sessions.begin() as session:
        await session.delete(await session.get(MileageVehicle, plate))
        session.add(MileageVehicle(plate=PLATE, uid=TRACKER.uid, vehicle_code="001",
                                   since=NOW.date(), checked_at=NOW + DAY, status="pending"))
    allowed = await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW + DAY)
    assert allowed.mapped == {PLATE: TRACKER.uid}


async def test_cached_vin_and_plate_stay_reserved_until_database_confirms_new_pair(sessions):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    replacement = replace(TRACKER, uid="new-tracker")
    held = await cache.resolve_stels_identity_cache(sessions, [replacement], FLEET, NOW + DAY)
    assert held.mapped == {} and held.blocked == {PLATE}
    new_card = {PLATE: ["002"]}
    held = await cache.resolve_stels_identity_cache(sessions, [TRACKER], new_card, NOW + 2 * DAY)
    assert held.mapped == {} and held.blocked == {PLATE}

    await add_order(sessions, plate=OTHER_PLATE)
    different_car = replace(replacement, name=OTHER_PLATE)
    held = await cache.resolve_stels_identity_cache(
        sessions, [different_car], {OTHER_PLATE: ["003"]}, NOW + 3 * DAY,
    )
    assert held.mapped == {} and held.details[OTHER_PLATE] == cache.OWNERSHIP_CHANGED
    held = await cache.resolve_stels_identity_cache(sessions, [TRACKER], new_card, NOW + 4 * DAY)
    assert held.mapped == {} and held.blocked == {PLATE}

    async with sessions.begin() as session:
        session.add(MileageVehicle(plate=PLATE, uid=TRACKER.uid, vehicle_code="002",
                                   since=NOW.date(), checked_at=NOW + 5 * DAY, status="pending"))
    allowed = await cache.resolve_stels_identity_cache(sessions, [TRACKER], new_card, NOW + 5 * DAY)
    assert allowed.mapped == {PLATE: TRACKER.uid}
    assert allowed.vehicle_codes == {PLATE: "002"}
    async with sessions() as session:
        rows = await cache.load_stels_identity_metadata_for_fleet(session)
        assert _utc(rows[PLATE, TRACKER.uid, "001"].first_confirmed_at) == NOW
        assert rows[PLATE, TRACKER.uid, "001"].paused_at is not None
        assert _utc(rows[PLATE, TRACKER.uid, "002"].first_confirmed_at) == NOW + 5 * DAY
        assert rows[PLATE, TRACKER.uid, "002"].paused_at is None


async def test_parallel_runs_cannot_replace_newer_registry_evidence(sessions):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    newer = NOW + 2 * DAY
    older = NOW + DAY
    results = await asyncio.gather(
        cache.resolve_stels_identity_cache(sessions, [OTHER], FLEET, newer),
        cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, older),
    )
    assert results[0].blocked == {PLATE}
    row = await latest(sessions)
    assert _utc(row.paused_at) == newer and _utc(row.last_confirmed_at) == NOW
    assert (await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, older)).obsolete
    assert (await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, newer)).obsolete
    async with sessions() as session:
        assert not await cache.stels_identity_run_is_current(session, older)
        assert await cache.stels_identity_run_is_current(session, newer)


def migration_config(url, *, output_buffer=None):
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"), output_buffer=output_buffer)
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(settings=Settings(_env_file=None, database_url=url), configure_logger=False)
    return config


@pytest.mark.parametrize("direct_start", (False, True))
def test_migration_adds_cache_and_round_trips_existing_vehicle_rows(tmp_path, direct_start):
    path = tmp_path / "migration.db"
    config = migration_config(f"sqlite+aiosqlite:///{path}")
    command.upgrade(config, "0023_stels_track_history")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            connection.execute(MileageVehicle.__table__.insert().values(
                plate=PLATE, uid=TRACKER.uid, vehicle_code="001", since=NOW.date(), checked_at=NOW, status="current",
            ))
            previous = connection.execute(select(MileageVehicle.__table__)).all()
            if direct_start:
                StelsIdentityCache.__table__.create(connection)
                StelsIdentityRun.__table__.create(connection)
                connection.execute(StelsIdentityRun.__table__.insert().values(id=1, checked_at=NOW))
        command.upgrade(config, "0024_stels_identity_cache")
        assert inspect(engine).has_table(StelsIdentityCache.__tablename__)
        assert inspect(engine).has_table(StelsIdentityRun.__tablename__)
        with engine.connect() as connection:
            assert connection.execute(select(MileageVehicle.__table__)).all() == previous
            assert not connection.execute(select(StelsIdentityCache.__table__)).all()
            assert bool(connection.execute(select(StelsIdentityRun.__table__)).all()) is direct_start
        command.downgrade(config, "0023_stels_track_history")
        assert not inspect(engine).has_table(StelsIdentityCache.__tablename__)
        assert not inspect(engine).has_table(StelsIdentityRun.__tablename__)
        with engine.connect() as connection:
            assert connection.execute(select(MileageVehicle.__table__)).all() == previous
    finally:
        engine.dispose()


async def test_missing_cache_schema_keeps_existing_runner_compatible(sessions):
    async with sessions.begin() as session:
        await session.execute(text("DROP TABLE mileage_stels_identity_cache"))
        await session.execute(text("DROP TABLE mileage_stels_identity_run"))
    assert await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW) is None
    assert await latest(sessions) is None


def test_postgres_migration_can_render_without_a_database():
    output = StringIO()
    config = migration_config("postgresql+asyncpg://user:password@localhost/test", output_buffer=output)
    command.upgrade(config, "0023_stels_track_history:0024_stels_identity_cache", sql=True)
    sql = output.getvalue()
    assert "CREATE TABLE IF NOT EXISTS mileage_stels_identity_cache" in sql
    assert "CREATE TABLE IF NOT EXISTS mileage_stels_identity_run" in sql
    assert "TIMESTAMP WITH TIME ZONE" in sql


@pytest.mark.parametrize("peer", [
    {"vin": None, "vin_issue": "invalid_length", "vin_tail_hint": "234567"},
    {"vin": None, "vin_visual": "XTA219010N2234567"},
    {"vin": "XTA219010N2234567"},
])
async def test_cached_tail_without_card_vin_is_paused_when_another_card_claims_it(sessions, peer):
    from zakaz.fleet_suffix import check_suffixes

    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    await record_period(sessions)
    snapshot = {"base": "Alpha", "vehicles": [{"code": "001", "plate": PLATE, "vin": ""}]}
    same = await cache.resolve_stels_identity_cache(
        sessions, [TRACKER], FLEET, NOW + DAY, suffix_check=check_suffixes([snapshot]),
    )
    assert same.mapped == {PLATE: TRACKER.uid}
    snapshot["vehicles"].append({"code": "002", "plate": OTHER_PLATE, **peer})
    changed = await cache.resolve_stels_identity_cache(
        sessions, [TRACKER], FLEET, NOW + 2 * DAY, suffix_check=check_suffixes([snapshot]),
    )
    assert not changed.mapped and changed.blocked == {PLATE}
    assert (await latest(sessions)).pause_reason == cache.EVIDENCE_CHANGED
    async with sessions() as session:
        assert (await session.scalar(select(StelsBindingPeriod))).valid_to is not None


async def test_official_plate_cannot_reuse_cache_after_current_vin_change(sessions):
    await add_order(sessions)
    await cache.resolve_stels_identity_cache(sessions, [TRACKER], FLEET, NOW)
    await record_period(sessions)
    resolved = await cache.resolve_stels_identity_cache(
        sessions, [replace(TRACKER, plate=PLATE)], FLEET, NOW + DAY,
        vins={(PLATE, "001"): "XWEHN512BK0001234"},
    )
    assert resolved.mapped == {} and resolved.blocked == {PLATE}
    assert (await latest(sessions)).pause_reason == cache.EVIDENCE_CHANGED
