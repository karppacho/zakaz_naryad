from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz import stels_observation
from zakaz.active_fleet import ActiveCar, ActiveFleet
from zakaz.fleet_suffix import SuffixCheck
from zakaz.mileage_daily import _lock_bindings
from zakaz.mileage_day import DayTrack
from zakaz.mileage_fleet import (
    FULL_VIN_BASIS,
    ROSTER_BASIS,
    MileageComparison,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsIdentityRun,
    _utc,
)
from zakaz.mileage_ledger import MileageLedger, StelsTrackVersion
from zakaz.stels import StelsObject
from zakaz.storage import Base, FleetOrderRow, VehicleHistoryRow

OLD, NEW = "А123ВС001", "Х456УР000"
OLD_CODE, NEW_CODE = "001", "002"
OLD_VIN, NEW_VIN = "XTA219010N1234567", "XTA219010N1765432"
UID = "tracker-7"
HOUR = timedelta(hours=1)
NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)
CHECKED = NOW - 6 * HOUR
START = NOW - 12 * HOUR

OLD_CAR = ActiveCar("Alpha", OLD_CODE, OLD, "Lada", None, OLD_VIN)
NEW_CAR = ActiveCar("Alpha", NEW_CODE, NEW, "Lada", None, NEW_VIN)
FLEET = ActiveFleet({OLD: (OLD_CAR,), NEW: (NEW_CAR,)}, set())
DIRECT = StelsObject(UID, NEW, f"{NEW} VIN {NEW_VIN}")
FALLBACK = StelsObject(UID, NEW_VIN, NEW)
SUFFIX = StelsObject(UID, f"VIN {NEW_VIN[-6:]}", NEW)


def observation(plate, uid, code, vin, checked_at=CHECKED):
    return SimpleNamespace(plate=plate, uid=uid, vehicle_code=code, vin=vin, checked_at=checked_at)


@pytest.fixture
async def registry(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'transfer.db'}")
    observations = {OLD: observation(OLD, UID, OLD_CODE, OLD_VIN)}

    async def last_observations(_session):
        return observations

    monkeypatch.setattr(stels_observation, "last_observations", last_observations)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as session:
            session.add_all([
                MileageVehicle(
                    plate=OLD, uid=UID, vehicle_code=OLD_CODE, since=START.date(),
                    checked_at=CHECKED, status="tracked", gps_km=161, through=CHECKED.date(),
                    as_of=CHECKED, reading_km=55000, reading_at=START, missing_days=2,
                    partial_days=1, services={"engine": "order-9"},
                ),
                StelsBindingPeriod(plate=OLD, uid=UID, vehicle_code=OLD_CODE,
                                   valid_from=START, basis=ROSTER_BASIS),
                StelsBindingPeriod(plate=OLD, uid="older", vehicle_code=OLD_CODE,
                                   valid_from=START - 2 * HOUR, valid_to=START - HOUR,
                                   basis="manual historical installation"),
                StelsBindingEvidence(plate=OLD, seen_at=CHECKED, verified_at=CHECKED, verified_since=START),
                MileageComparison(plate=OLD, end_id="odometer-2", start_id="odometer-1",
                                  measured_at=CHECKED, start_km=55000, end_km=55170, gps_km=161,
                                  difference_km=9, missing_days=0, partial_days=0, units=[],
                                  day_only=False, active=True),
                VehicleHistoryRow(plate=NEW, checked_at=CHECKED),
                FleetOrderRow(plate=NEW, number="9", order_date="2026-12-21",
                              summary="{}", vin=NEW_VIN, vehicle_code=NEW_CODE),
                StelsIdentityRun(id=1, checked_at=CHECKED),
            ])
        yield sessions, observations
    finally:
        await engine.dispose()


async def _release(sessions, objects=(DIRECT,), active=FLEET, now=NOW):
    from zakaz.stels_transfer import release_transfers

    return await release_transfers(sessions, objects, active, now=now)


async def test_release_ends_only_the_old_automatic_period_and_preserves_input(registry):
    sessions, _ = registry
    end = START + HOUR
    segment = (int(START.timestamp() * 1000), int(end.timestamp() * 1000), 30.0)
    track = DayTrack(START.date(), (segment,), 2, START, end, "partial")
    assert await MileageLedger(sessions).save_day(OLD, UID, track, checked_at=CHECKED, binding_since=START)

    assert await _release(sessions) == {OLD}
    assert await _release(sessions) == set()
    assert await _release(sessions, now=NOW - HOUR) == set()
    async with sessions() as session:
        vehicle = await session.get(MileageVehicle, OLD)
        assert (vehicle.uid, vehicle.vehicle_code, vehicle.status) == (None, None, "binding_review")
        assert _utc(vehicle.checked_at) == NOW
        assert vehicle.gps_km is vehicle.through is None
        assert (vehicle.missing_days, vehicle.partial_days, vehicle.reading_km) == (0, 0, 55000)
        assert _utc(vehicle.as_of) == _utc(vehicle.reading_at) == START
        assert vehicle.services == {"engine": "order-9"}
        assert await session.get(MileageVehicle, NEW) is None
        evidence = await session.get(StelsBindingEvidence, OLD)
        assert evidence.seen_at is evidence.verified_at is evidence.verified_since is None
        periods = list(await session.scalars(select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from)))
        assert [(_utc(row.valid_from), _utc(row.valid_to)) for row in periods] == [
            (START - 2 * HOUR, START - HOUR), (START, CHECKED),
        ]
        comparison = await session.get(MileageComparison, (OLD, "odometer-2"))
        assert not comparison.active and comparison.gps_km == 161
        order = await session.scalar(select(FleetOrderRow))
        assert order.vin == NEW_VIN
        version = await session.scalar(select(StelsTrackVersion))
        assert version.plate == OLD and version.uid == UID and version.segment_count == 1


async def test_fallback_transfer_retains_old_identity_proof(registry):
    sessions, _ = registry
    async with sessions.begin() as session:
        period = await session.get(StelsBindingPeriod, (OLD, START))
        period.basis = FULL_VIN_BASIS
        session.add(StelsIdentityCache(plate=OLD, uid=UID, vehicle_code=OLD_CODE, vin=OLD_VIN,
                                       source="stels_full_vin", fingerprint="past",
                                       first_confirmed_at=START, last_confirmed_at=CHECKED, check_due_at=NOW + HOUR))

    assert await _release(sessions, (FALLBACK,)) == {OLD}

    from zakaz.stels_identity_cache import TRANSFERRED

    async with sessions() as session:
        identity = await session.get(StelsIdentityCache, (OLD, UID, OLD_CODE))
        assert _utc(identity.paused_at) == NOW
        assert identity.pause_reason == TRANSFERRED
        assert identity.fingerprint == "past" and identity.vin == OLD_VIN


@pytest.mark.parametrize(("objects", "active"), [
    ((StelsObject(UID, NEW, NEW),), FLEET),
    ((StelsObject(UID, NEW, f"{NEW} {OLD_VIN}"),), FLEET),
    ((StelsObject(UID, NEW_VIN, f"{NEW} {OLD}"),), FLEET),
    ((StelsObject("changed-uid", OLD, f"{OLD} {OLD_VIN}"),), FLEET),
    ((DIRECT, DIRECT), FLEET),
    ((DIRECT, StelsObject("another", "", f"{NEW_VIN}")), FLEET),
    ((DIRECT, StelsObject("another", "", NEW)), FLEET),
    ((DIRECT,), replace(FLEET, conflicts={NEW})),
    ((DIRECT,), ActiveFleet({OLD: (OLD_CAR,), NEW: (NEW_CAR, OLD_CAR)}, set())),
    ((SUFFIX,), FLEET),
])
async def test_ambiguous_evidence_is_never_an_automatic_transfer(registry, objects, active):
    sessions, _ = registry
    assert await _release(sessions, objects, active) == set()
    async with sessions() as session:
        assert (await session.get(MileageVehicle, OLD)).uid == UID
        assert (await session.get(StelsBindingPeriod, (OLD, START))).valid_to is None


async def test_suffix_transfer_requires_fresh_unique_evidence(registry):
    sessions, _ = registry
    check = SuffixCheck(True, frozenset({NEW_VIN}), frozenset(), {NEW_VIN[-6:]: NEW})
    active = replace(FLEET, unique_suffix_vins=check.eligible_vins, suffix_check=check)
    assert await _release(sessions, (SUFFIX,), active) == {OLD}


@pytest.mark.parametrize("reason", ["manual", "revoked", "occupied", "later-registry", "later-observation",
                                   "missing-observation", "foreign-target-period", "uid-owner-collision"])
async def test_conflicts_or_stale_snapshot_do_not_release_the_previous_owner(registry, reason):
    sessions, observations = registry
    async with sessions.begin() as session:
        if reason == "manual":
            (await session.get(StelsBindingPeriod, (OLD, START))).basis = "manual installation"
        if reason == "revoked":
            order = await session.scalar(select(FleetOrderRow))
            order.vehicle_match_evidence = {"status": "revoked"}
        if reason == "occupied":
            session.add(MileageVehicle(plate=NEW, uid="already-attached", vehicle_code=NEW_CODE,
                                       since=START.date(), checked_at=CHECKED, status="tracked"))
        if reason == "later-registry":
            (await session.get(StelsIdentityRun, 1)).checked_at = NOW + HOUR
        if reason == "later-observation":
            observations[OLD].checked_at = NOW + HOUR
        if reason == "missing-observation":
            observations.clear()
        if reason == "foreign-target-period":
            session.add(StelsBindingPeriod(plate=NEW, uid="manual", vehicle_code=NEW_CODE,
                                           valid_from=START, basis="manual installation"))
        if reason == "uid-owner-collision":
            session.add(MileageVehicle(plate="А111АА000", uid=UID, vehicle_code="009",
                                       since=START.date(), checked_at=CHECKED, status="tracked"))

    assert await _release(sessions) == set()


async def test_return_of_same_uid_to_its_confirmed_previous_car_is_safe(registry):
    sessions, observations = registry
    assert await _release(sessions) == {OLD}
    later = NOW + HOUR
    async with sessions.begin() as session:
        session.add(MileageVehicle(plate=NEW, since=NOW.date(), checked_at=NOW,
                                   vehicle_code=NEW_CODE, uid=UID, status="tracked"))
        session.add(StelsBindingPeriod(plate=NEW, uid=UID, vehicle_code=NEW_CODE,
                                       valid_from=NOW, basis=ROSTER_BASIS))
    observations[NEW] = observation(NEW, UID, NEW_CODE, NEW_VIN, checked_at=NOW)
    back = StelsObject(UID, OLD, f"{OLD} VIN {OLD_VIN}")
    assert await _release(sessions, (back,), now=later) == {NEW}
    async with sessions() as session:
        first = await session.get(StelsBindingPeriod, (OLD, START))
        second = await session.get(StelsBindingPeriod, (NEW, NOW))
        assert (_utc(first.valid_to), _utc(second.valid_to)) == (CHECKED, NOW)

async def test_release_uses_the_caller_transaction_and_retries_after_rollback(registry):
    from zakaz.stels_transfer import release_transfers_locked

    sessions, _ = registry
    with pytest.raises(RuntimeError, match="registry simulation"):
        async with sessions.begin() as session:
            await _lock_bindings(session)
            assert await release_transfers_locked(session, (DIRECT,), FLEET, now=NOW) == {OLD}
            raise RuntimeError("registry simulation")

    async with sessions() as session:
        assert (await session.get(MileageVehicle, OLD)).uid == UID
        assert (await session.get(StelsBindingPeriod, (OLD, START))).valid_to is None
        assert (await session.get(MileageComparison, (OLD, "odometer-2"))).active

    assert await _release(sessions) == {OLD}


async def test_release_never_rewrites_an_already_closed_period(registry):
    sessions, _ = registry
    async with sessions.begin() as session:
        (await session.get(StelsBindingPeriod, (OLD, START))).valid_to = CHECKED
        evidence = await session.get(StelsBindingEvidence, OLD)
        evidence.seen_at = evidence.verified_at = evidence.verified_since = None

    assert await _release(sessions) == {OLD}
    async with sessions() as session:
        period = await session.get(StelsBindingPeriod, (OLD, START))
        assert _utc(period.valid_to) == CHECKED


async def test_resolver_releases_uid_before_claim_and_rejects_stale_registries(registry):
    from zakaz.stels_identity_cache import resolve_stels_identity_cache

    sessions, _ = registry
    fleet = {plate: FLEET.codes(plate) for plate in FLEET.cards}
    vins = {(OLD, OLD_CODE): OLD_VIN, (NEW, NEW_CODE): NEW_VIN}
    options = dict(vins=vins, transfer_fleet=FLEET)
    accepted = await resolve_stels_identity_cache(sessions, [FALLBACK], fleet, NOW, **options)
    assert accepted.mapped == {NEW: UID}

    old_registry = [StelsObject(UID, OLD, f"{OLD} VIN {OLD_VIN}")]
    assert (await resolve_stels_identity_cache(sessions, old_registry, fleet, NOW - HOUR, **options)).obsolete
    assert (await resolve_stels_identity_cache(sessions, old_registry, fleet, NOW, **options)).obsolete
    repeated = await resolve_stels_identity_cache(sessions, [FALLBACK], fleet, NOW, **options)
    assert repeated.mapped == {NEW: UID}

    async with sessions() as session:
        source = await session.get(MileageVehicle, OLD)
        period = await session.get(StelsBindingPeriod, (OLD, START))
        assert source.uid is None and _utc(period.valid_to) == CHECKED


async def _free_previous_target(sessions, observations):
    third = "А111АА000"
    code = "003"
    vin = "XTA219010N1198765"
    old_uid = "old-target-device"
    released_at = NOW - HOUR
    async with sessions.begin() as session:
        session.add_all([
            MileageVehicle(plate=NEW, uid=old_uid, vehicle_code=NEW_CODE, since=START.date(),
                           status="tracked", checked_at=CHECKED),
            StelsBindingPeriod(plate=NEW, uid=old_uid, vehicle_code=NEW_CODE, valid_from=START,
                               basis=FULL_VIN_BASIS),
            StelsBindingEvidence(plate=NEW, verified_since=START, verified_at=CHECKED, seen_at=CHECKED),
            StelsIdentityCache(plate=NEW, uid=old_uid, vehicle_code=NEW_CODE, vin=NEW_VIN,
                               source="stels_full_vin", fingerprint="previous-device",
                               first_confirmed_at=START, last_confirmed_at=CHECKED, check_due_at=NOW + HOUR),
        ])
    observations[NEW] = observation(NEW, old_uid, NEW_CODE, NEW_VIN)
    active = replace(FLEET, cards={**FLEET.cards, third: (ActiveCar("Alpha", code, third, "Lada", None, vin),)})
    assert await _release(sessions, [StelsObject(old_uid, third, f"{third} VIN {vin}")], active, released_at) == {NEW}
    return old_uid


@pytest.mark.parametrize("tracker", [DIRECT, FALLBACK])
async def test_proven_transfer_reserves_previously_released_destination_without_its_old_path(registry, tracker):
    from zakaz.mileage_daily import _claim
    from zakaz.stels_observation import Observation

    sessions, observations = registry
    previous_uid = await _free_previous_target(sessions, observations)
    if tracker is DIRECT:
        assert await _release(sessions, (tracker,)) == {OLD}
    else:
        from zakaz.stels_identity_cache import resolve_stels_identity_cache

        fleet = {plate: FLEET.codes(plate) for plate in FLEET.cards}
        result = await resolve_stels_identity_cache(
            sessions, [tracker], fleet, NOW,
            vins={(OLD, OLD_CODE): OLD_VIN, (NEW, NEW_CODE): NEW_VIN}, transfer_fleet=FLEET,
        )
        assert result.mapped == {NEW: UID} and NEW not in result.blocked

    # Simulate interruption between resolver and _claim followed by a newer run.
    retried_at = NOW + HOUR
    assert await _release(sessions, (tracker,), now=retried_at) == set()
    async with sessions() as session:
        owner = await session.get(MileageVehicle, NEW)
        assert (owner.uid, owner.vehicle_code, owner.status) == (UID, NEW_CODE, "pending")
        assert owner.gps_km is owner.through is None
        evidence = await session.get(StelsBindingEvidence, NEW)
        assert evidence.seen_at is evidence.verified_at is evidence.verified_since is None
        periods = list(await session.scalars(select(StelsBindingPeriod).where(StelsBindingPeriod.plate == NEW)))
        assert [(period.uid, _utc(period.valid_to)) for period in periods] == [(previous_uid, CHECKED)]

    observed = Observation(NEW, previous_uid, NEW_CODE, NEW_VIN, CHECKED, START, FULL_VIN_BASIS)
    basis = ROSTER_BASIS if tracker is DIRECT else FULL_VIN_BASIS
    assert await _claim(sessions, NEW, NEW_CODE, UID, START.date(), retried_at, "",
                        present=True, binding_verified=True, save_evidence=True, save_period=True,
                        basis=basis, observed=observed, vin=NEW_VIN) == retried_at
    async with sessions() as session:
        previous = await session.get(StelsBindingPeriod, (NEW, START))
        current = await session.get(StelsBindingPeriod, (NEW, retried_at))
        assert previous.uid == previous_uid and _utc(previous.valid_to) == CHECKED
        assert current.uid == UID and current.valid_to is None


async def test_suffix_only_does_not_replace_a_different_uid_on_previously_released_target(registry):
    sessions, observations = registry
    await _free_previous_target(sessions, observations)
    check = SuffixCheck(True, frozenset({NEW_VIN}), frozenset(), {NEW_VIN[-6:]: NEW})
    active = replace(FLEET, unique_suffix_vins=check.eligible_vins, suffix_check=check)
    assert await _release(sessions, (SUFFIX,), active) == set()

async def test_release_seals_the_previously_observed_section_only(registry):
    from zakaz.stels_assignment import StelsAssignment
    from zakaz.stels_observation import StelsObservation

    sessions, _ = registry
    async with sessions.begin() as session:
        for checked in (START, CHECKED):
            session.add(StelsObservation(
                plate=OLD, uid=UID, vehicle_code=OLD_CODE, vin=OLD_VIN, checked_at=checked,
                binding_since=START, basis=ROSTER_BASIS,
            ))
    assert await _release(sessions) == {OLD}
    assert await _release(sessions) == set()
    async with sessions() as session:
        proofs = list(await session.scalars(select(StelsAssignment).where(StelsAssignment.plate == OLD)))
        assert [(_utc(row.start), _utc(row.end), row.uid) for row in proofs] == [(START, CHECKED, UID)]


TARGET_STS = "0123456789"
PLAIN_DIRECT = StelsObject(UID, NEW, f"Автомобиль {NEW}")
DOCUMENTED_FLEET = replace(FLEET, cards={OLD: (OLD_CAR,), NEW: (replace(NEW_CAR, certificate=TARGET_STS),)})


async def _native_order_snapshot(sessions, *, certificate=TARGET_STS, verified=True):
    from pydantic import TypeAdapter

    from zakaz.one_c_search import OrderCandidate
    from zakaz.onec_snapshot import OneCSnapshot

    async with sessions.begin() as session:
        row = await session.scalar(select(FleetOrderRow))
        order = OrderCandidate(row.number, row.order_date, row.plate)
        row.summary = TypeAdapter(OrderCandidate).dump_json(order, exclude={"vin"}).decode()
        row.snapshot = OneCSnapshot(
            document={"number": row.number, "date": row.order_date},
            vehicle_display=f"{row.plate} - {certificate}",
            plate=row.plate, vin=NEW_VIN, source_identity_verified=verified,
        ).model_dump(mode="json")


async def test_real_direct_plate_format_can_transfer_using_independent_1c_order(registry):
    sessions, _ = registry
    await _native_order_snapshot(sessions)

    assert await _release(sessions, (PLAIN_DIRECT,), DOCUMENTED_FLEET) == {OLD}
    async with sessions() as session:
        assert _utc((await session.get(StelsBindingPeriod, (OLD, START))).valid_to) == CHECKED


@pytest.mark.parametrize("reason", ["no-document", "unverified-order", "wrong-certificate",
                                   "conflicting-tracker-vin", "conflicting-tracker-tail", "master-only"])
async def test_plain_direct_requires_independent_uncontradicted_1c_identity(registry, reason):
    sessions, _ = registry
    tracker = PLAIN_DIRECT
    if reason in {"unverified-order", "wrong-certificate", "conflicting-tracker-vin", "conflicting-tracker-tail"}:
        await _native_order_snapshot(sessions, certificate="9876543210" if reason == "wrong-certificate" else TARGET_STS,
                                     verified=reason != "unverified-order")
    if reason == "conflicting-tracker-vin":
        tracker = replace(PLAIN_DIRECT, custom_name=f"VIN {OLD_VIN}")
    if reason == "conflicting-tracker-tail":
        tracker = replace(PLAIN_DIRECT, custom_name=f"VIN {OLD_VIN[-6:]}")
    if reason == "master-only":
        async with sessions.begin() as session:
            order = await session.scalar(select(FleetOrderRow))
            order.vehicle_match_evidence = dict(
                source="Alpha", sts=TARGET_STS, master_vin=NEW_VIN,
                basis="master_full_vin", unique_vin_for_plate=True,
            )

    assert await _release(sessions, (tracker,), DOCUMENTED_FLEET) == set()


async def test_plain_direct_accepts_persisted_printed_vin_of_exact_verified_order(registry):
    sessions, _ = registry
    async with sessions.begin() as session:
        row = await session.scalar(select(FleetOrderRow))
        row.vehicle_match_evidence = dict(
            source="Alpha", sts=TARGET_STS, basis="last_order_certificate", printed_vin=NEW_VIN,
            source_order={"plate": row.plate, "number": row.number, "order_date": row.order_date},
        )
    assert await _release(sessions, (PLAIN_DIRECT,), DOCUMENTED_FLEET) == {OLD}


async def test_plain_direct_does_not_use_shared_certificate_to_identify_the_car(registry):
    sessions, _ = registry
    await _native_order_snapshot(sessions)
    duplicate = replace(OLD_CAR, certificate=TARGET_STS)
    active = replace(DOCUMENTED_FLEET, cards={**DOCUMENTED_FLEET.cards, OLD: (duplicate,)})
    assert await _release(sessions, (PLAIN_DIRECT,), active) == set()
