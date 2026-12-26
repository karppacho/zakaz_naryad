from asyncio import gather
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz import active_fleet
from zakaz.fleet_store import HistoryStore
from zakaz.mileage_day import day_bounds
from zakaz.mileage_fleet import (
    AUTO_IDENTITY_BASIS,
    FULL_VIN_BASIS,
    ROSTER_BASIS,
    MileageComparison,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsIdentityRun,
    StelsRosterRun,
)
from zakaz.mileage_ledger import MileageReadingRow
from zakaz.one_c_search import FleetVehicle
from zakaz.stels_assignment import (
    Assignment,
    StelsAssignment,
    load_assignments,
    matches_assignment,
    record_assignment,
    revoke_assignment,
    validate_assignment,
    validated_assignments,
)
from zakaz.stels_identity_cache import OFFICIAL_PLATE
from zakaz.storage import Base, CurrentFleetVehicleRow, ServiceMeta

NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)
CHECKED = NOW - timedelta(hours=1)
PERIOD_START = CHECKED - timedelta(hours=1)
PLATE, OTHER_PLATE = "А123ВС001", "Х456УР000"
VIN, OTHER_VIN = "XTA219010N1234567", "XWEHN512BK0009876"
PROOF = Assignment(PLATE, "tracker-1", "001", VIN,
                   NOW - timedelta(days=5), PERIOD_START, "Монтажный акт 42, журнал СТЕЛС")


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'assignments.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[
                model.__table__ for model in (
                    ServiceMeta, CurrentFleetVehicleRow, MileageVehicle, StelsBindingEvidence,
                    StelsBindingPeriod, StelsIdentityCache, StelsIdentityRun, StelsRosterRun, StelsAssignment,
                    MileageReadingRow, MileageComparison,
                )
            ])
        sessions = async_sessionmaker(engine)
        await HistoryStore(sessions).replace_current_fleet((fleet_car(),), started_at=CHECKED)
        async with sessions.begin() as session:
            session.add_all([
                MileageVehicle(plate=PLATE, uid=PROOF.uid, vehicle_code=PROOF.vehicle_code,
                               since=CHECKED.date(), checked_at=CHECKED, status="tracked"),
                StelsBindingEvidence(plate=PLATE, seen_at=CHECKED, verified_at=CHECKED,
                                     verified_since=PERIOD_START),
                StelsBindingPeriod(plate=PLATE, uid=PROOF.uid, vehicle_code=PROOF.vehicle_code,
                                   valid_from=PERIOD_START, basis=ROSTER_BASIS),
                StelsRosterRun(id=1, checked_at=CHECKED, unregistered_uids=[]),
            ])
        yield sessions
    finally:
        await engine.dispose()


def fleet_car(code=PROOF.vehicle_code, plate=PLATE, vin=VIN):
    return FleetVehicle(code=code, registration=plate, model="Granta", registration_certificate="1234567890", vin=vin)


def identity(plate=PLATE, uid=PROOF.uid, code=PROOF.vehicle_code, vin=VIN, **kwargs):
    return StelsIdentityCache(plate=plate, uid=uid, vehicle_code=code, vin=vin,
                              source="stels_full_vin", fingerprint="",
                              first_confirmed_at=PROOF.start, last_confirmed_at=CHECKED,
                              check_due_at=NOW + timedelta(days=1), **kwargs)


async def active_proofs(sessions):
    async with sessions() as session:
        return await load_assignments(session)


async def test_assignment_is_independent_and_auditable(sessions):
    async with sessions.begin() as session:
        session.add(StelsBindingPeriod(plate=PLATE, uid=PROOF.uid, vehicle_code="0 01",
                                       valid_from=PROOF.start, valid_to=PROOF.end,
                                       basis="Старое автоматическое сопоставление"))

    msk = timezone(timedelta(hours=3))
    input_proof = replace(PROOF, start=PROOF.start.astimezone(msk), end=PROOF.end.astimezone(msk))
    assert await record_assignment(sessions, input_proof, now=NOW)
    assert not await record_assignment(sessions, PROOF, now=NOW + timedelta(minutes=5))
    loaded, = await active_proofs(sessions)
    assert loaded == PROOF
    assert loaded.start.tzinfo is UTC and loaded.end.tzinfo is UTC
    async with sessions() as session:
        await validate_assignment(session, loaded, now=NOW)

    # Even if the current owner changes, an operator can revoke the earlier document.
    async with sessions.begin() as session:
        (await session.get(MileageVehicle, PLATE)).status = "binding_review"
    revoked_at = NOW + timedelta(minutes=10)
    assert await revoke_assignment(sessions, PROOF, now=revoked_at)
    assert not await revoke_assignment(sessions, PROOF, now=revoked_at)
    assert await active_proofs(sessions) == []
    async with sessions() as session:
        with pytest.raises(ValueError, match="отозвано"):
            await validate_assignment(session, loaded, now=revoked_at)
        recorded, = await session.scalars(select(StelsAssignment))
        assert recorded.source == PROOF.source
        assert recorded.recorded_at.replace(tzinfo=UTC) == NOW
        assert recorded.revoked_at.replace(tzinfo=UTC) == revoked_at
        periods = list(await session.scalars(select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from)))
        assert [p.valid_to for p in periods] == [PROOF.end.replace(tzinfo=None), None]

    async with sessions.begin() as session:
        (await session.get(MileageVehicle, PLATE)).status = "tracked"
    assert not await record_assignment(sessions, PROOF, now=revoked_at)
    assert await active_proofs(sessions) == []


async def install_reference(sessions):
    rebind = NOW - timedelta(days=2)
    async with sessions.begin() as session:
        period = await session.get(StelsBindingPeriod, (PLATE, PERIOD_START))
        period.valid_from = rebind
        (await session.get(StelsBindingEvidence, PLATE)).verified_since = rebind
    proof = replace(PROOF, end=rebind)
    assert await record_assignment(sessions, proof, now=NOW)
    return proof, rebind


def reading(event_id, at, km, *, gps_from=None, day_only=False):
    return MileageReadingRow(plate=PLATE, event_id=event_id, mileage=km,
                             measured_at=at, gps_from=gps_from or at, day_only=day_only,
                             checked_at=NOW + timedelta(minutes=5), services=[], active=True)


def comparison(start, end):
    return MileageComparison(plate=PLATE, start_id=start.event_id, end_id=end.event_id,
                             start_km=start.mileage, end_km=end.mileage, measured_at=end.measured_at,
                             gps_km=float(end.mileage - start.mileage + 5), difference_km=5.0,
                             missing_days=0, partial_days=0, units=[], day_only=start.day_only or end.day_only,
                             active=True)


@pytest.mark.parametrize("withdrawal", ["used", "late", "current_only"])
async def test_revoke_withdraws_only_a_comparison_that_could_use_the_installation(sessions, withdrawal):
    proof, rebind = await install_reference(sessions)
    if withdrawal == "current_only":
        proof = replace(proof, start=rebind, end=rebind + timedelta(hours=5), source="Акт текущего периода")
        assert await record_assignment(sessions, proof, now=NOW)
    old = reading("before", rebind - timedelta(days=1), 1000)
    first_on_current = reading("after", rebind + timedelta(hours=4), 1100)
    latest = reading("latest", rebind + timedelta(hours=10), 1200)
    async with sessions.begin() as session:
        session.add_all((old, first_on_current, latest, comparison(old, first_on_current),
                         comparison(first_on_current, latest)))
        row = await session.get(MileageVehicle, PLATE)
        row.checked_at = NOW + timedelta(minutes=5)
        (await session.get(StelsBindingEvidence, PLATE)).verified_at = row.checked_at
        row.through = NOW.date() - timedelta(days=1)
        row.reading_at = latest.measured_at
        row.reading_km = latest.mileage
        row.gps_km = 50.0
        row.as_of = rebind + timedelta(hours=15)
        if withdrawal == "late":
            # Evidence unavailable when the projections were built must not invalidate them.
            (await session.scalar(select(StelsAssignment))).recorded_at = NOW + timedelta(minutes=10)
    assert await revoke_assignment(sessions, proof, now=NOW + timedelta(hours=1))
    async with sessions() as session:
        active = await session.scalars(select(MileageComparison.end_id).where(MileageComparison.active.is_(True)))
        assert set(active) == ({"latest"} if withdrawal == "used" else {"after", "latest"})
        historical = await session.get(MileageComparison, (PLATE, "after"))
        assert historical.difference_km == 5.0
        row = await session.get(MileageVehicle, PLATE)
        assert row.gps_km == 50.0 and row.status == "tracked"
        assert set(await session.scalars(select(MileageReadingRow.event_id))) == {"before", "after", "latest"}


@pytest.mark.parametrize("day_only", [False, True])
async def test_revoke_clears_a_dependent_estimate_but_not_its_odometer_or_service(sessions, day_only):
    proof, rebind = await install_reference(sessions)
    odometer = day_bounds(rebind.date())[0] if day_only else rebind - timedelta(hours=1)
    as_of = rebind + timedelta(hours=10)
    through = NOW.date() - timedelta(days=1)
    async with sessions.begin() as session:
        row = await session.get(MileageVehicle, PLATE)
        row.checked_at = NOW + timedelta(minutes=5)
        (await session.get(StelsBindingEvidence, PLATE)).verified_at = row.checked_at
        row.through = through
        row.reading_at = odometer
        row.reading_km = 1200
        row.day_only = day_only
        row.gps_km = 80.0
        row.as_of = as_of
        row.partial_days = 1
        row.services = {"engine": {"km": 1150}}
    assert await revoke_assignment(sessions, proof, now=NOW + timedelta(hours=1))
    async with sessions() as session:
        row = await session.get(MileageVehicle, PLATE)
        if day_only:
            # The actual GPS anchor is after the installation window, even
            # though the date of the order starts before the binding.
            assert row.status == "tracked" and row.gps_km == 80.0 and row.partial_days == 1
            assert row.as_of.replace(tzinfo=UTC) == as_of
        else:
            assert row.status == "partial" and row.gps_km is None and row.partial_days == 0
            assert row.as_of.replace(tzinfo=UTC) == odometer
        assert row.reading_at.replace(tzinfo=UTC) == odometer and row.reading_km == 1200
        assert row.through == through and row.services == {"engine": {"km": 1150}}
        period = await session.get(StelsBindingPeriod, (PLATE, rebind))
        assert period.uid == proof.uid and period.valid_to is None
        assert (await session.get(StelsBindingEvidence, PLATE)).verified_since.replace(tzinfo=UTC) == rebind


async def test_concurrent_exact_records_are_idempotent(sessions):
    recorded = await gather(*(record_assignment(sessions, PROOF, now=NOW) for _ in range(2)))
    assert sorted(recorded) == [False, True]
    assert await active_proofs(sessions) == [PROOF]


@pytest.mark.parametrize("changes", [
    {"vin": "0123456"}, {"vin": "ХTA219010N1234567"}, {"vin": "A" * 17}, {"vin": OTHER_VIN},
    {"plate": "123"}, {"plate": OTHER_PLATE}, {"uid": "other-device"}, {"vehicle_code": "other"},
    {"source": "  "}, {"source": ROSTER_BASIS}, {"start": PROOF.start.replace(tzinfo=None)},
    {"end": PROOF.end.replace(tzinfo=None)}, {"end": PROOF.start},
    {"end": NOW + timedelta(seconds=1)},
])
async def test_invalid_claims_make_no_changes(sessions, changes):
    with pytest.raises(ValueError):
        await record_assignment(sessions, replace(PROOF, **changes), now=NOW)
    assert await active_proofs(sessions) == []


def test_matches_requires_all_four_keys_and_strict_vin():
    assert matches_assignment(PROOF, PLATE, PROOF.uid, "0 01", VIN)
    assert not matches_assignment(PROOF, OTHER_PLATE, PROOF.uid, PROOF.vehicle_code, VIN)
    assert not matches_assignment(PROOF, PLATE, "other", PROOF.vehicle_code, VIN)
    assert not matches_assignment(PROOF, PLATE, PROOF.uid, "2", VIN)
    assert not matches_assignment(PROOF, PLATE, PROOF.uid, PROOF.vehicle_code, VIN[1:])
    assert not matches_assignment(PROOF, PLATE, PROOF.uid, PROOF.vehicle_code, "Х" + VIN[1:])


@pytest.mark.parametrize("key, value", [
    ("plate", PLATE), ("uid", PROOF.uid), ("vehicle_code", "0 01"), ("vin", VIN),
])
async def test_overlapping_foreign_assignment_competes_on_any_key(sessions, key, value):
    foreign = dict(plate=OTHER_PLATE, uid="tracker-2", vehicle_code="002", vin=OTHER_VIN)
    foreign[key] = value
    async with sessions.begin() as session:
        session.add(StelsAssignment(**foreign, start=PROOF.start, end=PROOF.end,
                                    source="Другой акт монтажа", recorded_at=CHECKED))
    with pytest.raises(ValueError):
        await record_assignment(sessions, PROOF, now=NOW)


@pytest.mark.parametrize("key, value", [
    ("plate", PLATE), ("uid", PROOF.uid), ("vehicle_code", "0 01"), ("vin", VIN),
])
async def test_overlapping_old_period_competes_even_without_assignment(sessions, key, value):
    foreign = dict(plate=OTHER_PLATE, uid="tracker-2", vehicle_code="002")
    if key != "vin":
        foreign[key] = value
    async with sessions.begin() as session:
        session.add(StelsBindingPeriod(**foreign, valid_from=PROOF.start,
                                       valid_to=PROOF.end, basis="Прежняя установка"))
        if key == "vin":
            session.add(identity(foreign["plate"], foreign["uid"], foreign["vehicle_code"],
                                 vin=VIN))
    with pytest.raises(ValueError):
        await record_assignment(sessions, PROOF, now=NOW)


async def test_foreign_periods_touching_either_boundary_do_not_overlap(sessions):
    proof = replace(PROOF, end=PROOF.end - timedelta(hours=1))
    async with sessions.begin() as session:
        session.add_all([
            StelsBindingPeriod(plate=OTHER_PLATE, uid=PROOF.uid, vehicle_code="002",
                               valid_from=proof.start - timedelta(days=1), valid_to=proof.start, basis="Акт 1"),
            StelsBindingPeriod(plate=OTHER_PLATE, uid="tracker-2", vehicle_code="0 01",
                               valid_from=proof.end, valid_to=PERIOD_START, basis="Акт 2"),
        ])
    assert await record_assignment(sessions, proof, now=NOW)


@pytest.mark.parametrize("condition", ["duplicate", "stale", "paused", "unregistered", "replaced", "retired", "newer_identity"])
async def test_revalidation_disallows_a_current_owner_that_no_longer_qualifies(sessions, condition):
    assert await record_assignment(sessions, PROOF, now=NOW)
    async with sessions.begin() as session:
        if condition == "duplicate":
            session.add(MileageVehicle(plate=OTHER_PLATE, uid=PROOF.uid, vehicle_code="002",
                                       since=CHECKED.date(), checked_at=CHECKED, status="tracked"))
        elif condition == "paused":
            session.add(identity(paused_at=CHECKED, pause_reason="Несовпадение VIN"))
        elif condition == "newer_identity":
            session.add(StelsIdentityRun(id=1, checked_at=NOW, check_due_at=NOW))
        elif condition == "unregistered":
            (await session.get(StelsRosterRun, 1)).unregistered_uids = [PROOF.uid]
    now = NOW
    if condition == "stale":
        now += timedelta(days=2)
    if condition == "replaced":
        await HistoryStore(sessions).replace_current_fleet((fleet_car(vin=OTHER_VIN),), started_at=NOW)
    if condition == "retired":
        await HistoryStore(sessions).replace_current_fleet(
            (fleet_car(plate=OTHER_PLATE, vin=OTHER_VIN),), started_at=NOW)
    async with sessions() as session:
        with pytest.raises(ValueError):
            await validate_assignment(session, PROOF, now=now)


@pytest.mark.parametrize("basis, reason, paused_at, vin, allowed", [
    (ROSTER_BASIS, OFFICIAL_PLATE, PERIOD_START, VIN, True),
    (ROSTER_BASIS, OFFICIAL_PLATE, PERIOD_START + timedelta(seconds=1), VIN, False),
    (ROSTER_BASIS, OFFICIAL_PLATE, PERIOD_START, OTHER_VIN, False),
    (ROSTER_BASIS, "Трекер не найден", PERIOD_START, VIN, False),
    (FULL_VIN_BASIS, OFFICIAL_PLATE, PERIOD_START, VIN, False),
    (FULL_VIN_BASIS, None, None, VIN, True),
    (AUTO_IDENTITY_BASIS, None, None, VIN, False),
])
async def test_current_period_requires_proof_even_after_a_switch_to_official_plate(
    sessions, basis, reason, paused_at, vin, allowed,
):
    async with sessions.begin() as session:
        period = await session.get(StelsBindingPeriod, (PLATE, PERIOD_START))
        period.basis = basis
        session.add(identity(vin=vin, paused_at=paused_at, pause_reason=reason))
    if allowed:
        assert await record_assignment(sessions, PROOF, now=NOW)
        async with sessions() as session:
            assert await validated_assignments(session, now=NOW) == [PROOF]
    else:
        with pytest.raises(ValueError):
            await record_assignment(sessions, PROOF, now=NOW)
        assert await active_proofs(sessions) == []


async def test_bulk_validation_matches_individual_gate_and_reads_fleet_once(sessions, monkeypatch):
    earlier = replace(PROOF, start=PROOF.start - timedelta(days=4),
                      end=PROOF.start - timedelta(days=3), source="Ещё один акт")
    competitor = replace(earlier, plate=OTHER_PLATE, source="Акт для другого госномера")
    future = replace(earlier, start=earlier.start - timedelta(days=2),
                     end=earlier.start - timedelta(days=1), source="Поздняя запись")
    revoked = replace(future, source="Отозванный акт")
    assert await record_assignment(sessions, PROOF, now=NOW)
    async with sessions.begin() as session:
        session.add_all([
            StelsAssignment(**asdict(earlier), recorded_at=NOW),
            StelsAssignment(**asdict(competitor), recorded_at=NOW),
            StelsAssignment(**asdict(future), recorded_at=NOW + timedelta(minutes=5)),
            StelsAssignment(**asdict(revoked), recorded_at=CHECKED, revoked_at=NOW),
        ])

    async with sessions() as session:
        await validate_assignment(session, PROOF, now=NOW)
        for rejected in (earlier, competitor, future, revoked):
            with pytest.raises(ValueError):
                await validate_assignment(session, rejected, now=NOW)

    calls = []
    load = active_fleet.load_active_fleet

    async def counted(session, **kwargs):
        calls.append(True)
        return await load(session, **kwargs)

    monkeypatch.setattr(active_fleet, "load_active_fleet", counted)
    async with sessions() as session:
        assert await validated_assignments(session, now=NOW) == [PROOF]
        assert calls == [True]
        calls.clear()
        assert await validated_assignments(session, now=NOW, plate=PLATE) == [PROOF]
        assert calls == [True]


async def test_read_without_migration_returns_no_assignments_and_does_not_create_table(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        sessions = async_sessionmaker(engine)
        assert await active_proofs(sessions) == []
        async with sessions() as session:
            assert await validated_assignments(session, now=NOW) == []
        async with engine.connect() as conn:
            assert not await conn.run_sync(lambda sync: inspect(sync).has_table(StelsAssignment.__tablename__))
    finally:
        await engine.dispose()


def test_additive_migration_and_downgrade_preserve_audit(tmp_path):
    migration = Path(__file__).resolve().parents[1] / "migrations/versions/0034_stels_assignments.py"
    spec = spec_from_file_location("assignments_migration", migration)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    try:
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            assert conn.scalar(select(StelsAssignment.id)) is None
            module.downgrade()
            assert not inspect(conn).has_table(StelsAssignment.__tablename__)
            module.upgrade()
            conn.execute(StelsAssignment.__table__.insert(), {
                "plate": PLATE, "uid": PROOF.uid, "vehicle_code": PROOF.vehicle_code, "vin": VIN,
                "start": PROOF.start, "end": PROOF.end, "source": PROOF.source, "recorded_at": CHECKED,
                "revoked_at": NOW,
            })
            with pytest.raises(RuntimeError):
                module.downgrade()
            assert conn.scalar(select(StelsAssignment.source)) == PROOF.source
    finally:
        engine.dispose()
