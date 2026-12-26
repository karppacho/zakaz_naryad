"""One continuous installation, interrupted proof, and a fresh repair odometer."""
from datetime import date, timedelta

import pytest
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.engine_due import evaluate
from zakaz.engine_due_stels import collect_stels
from zakaz.fleet_store import HistoryStore
from zakaz.maintenance_source import load_mileage_readings
from zakaz.mileage_check import _stored_report
from zakaz.mileage_daily import _refresh
from zakaz.mileage_day import DayTrack, day_bounds
from zakaz.mileage_fleet import (
    AUTO_IDENTITY_BASIS,
    SUFFIX_BASIS,
    MileageComparison,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsRosterRun,
)
from zakaz.mileage_ledger import MileageLedger, StelsTrackVersion
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument
from zakaz.storage import Base, FleetOrderRow, ServiceMeta, VehicleHistoryRow

PLATE, CODE, UID, VIN = "А123ВС00", "V17", "tracker-1", "XTA219010N1234567"
DAY = date(2026, 11, 20)
START, END = day_bounds(DAY)
H = timedelta(hours=1)
NOW = END + 12 * H
CURRENT = END + 10 * H
OLD = START - 3 * H


def _order(number, stamp, km, reason=""):
    order = OrderCandidate(number, stamp, PLATE, km, reason=reason)
    doc = OneCSnapshot(document=SnapshotDocument(number=number, date=stamp), vehicle_display=PLATE,
                       plate=PLATE, mileage=km, source_identity_verified=True)
    return FleetOrderRow(plate=PLATE, number=number, order_date=stamp, snapshot=doc.model_dump(mode="json"),
                         summary=TypeAdapter(OrderCandidate).dump_json(order).decode(),
                         vehicle_code=CODE, vin=VIN, vin_conflict=False)


def _track(day, km=240):
    left, right = day_bounds(day)
    ticks = [int((left + i * H).timestamp() * 1000) for i in range(25)]
    return DayTrack(day, tuple((a, b, km / 24) for a, b in zip(ticks, ticks[1:])), 24, left, right, "complete")


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'recovery.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        store = HistoryStore(factory)
        for base in ("Alpha", "Beta", "Gamma"):
            await store.replace_current_fleet((FleetVehicle(CODE, PLATE, "Car", "1111111111", VIN),),
                                              started_at=NOW, base=base)
        async with factory.begin() as s:
            s.add(ServiceMeta(key="fleet.order_register_at", value=NOW.isoformat()))
            s.add(VehicleHistoryRow(plate=PLATE, checked_at=NOW))
            s.add(_order("001", "01.06.2026", 10000, "ТО ДВС + АКПП"))
            s.add(_order("020", "19.11.2026", 20000))
            s.add(MileageVehicle(plate=PLATE, checked_at=NOW, status="partial", since=DAY, through=DAY,
                                 uid=UID, vehicle_code=CODE))
            s.add(StelsBindingEvidence(plate=PLATE, seen_at=NOW, verified_at=NOW, verified_since=CURRENT))
            s.add(StelsRosterRun(id=1, checked_at=NOW, unregistered_uids=[]))
            s.add(StelsBindingPeriod(plate=PLATE, uid=UID, vehicle_code=CODE,
                                     valid_from=OLD, valid_to=END + 8 * H, basis=AUTO_IDENTITY_BASIS))
            s.add(StelsBindingPeriod(plate=PLATE, uid=UID, vehicle_code=CODE, valid_from=CURRENT, basis=SUFFIX_BASIS))
            s.add(StelsIdentityCache(plate=PLATE, uid=UID, vehicle_code=CODE, vin=VIN,
                                     source="stels_vin_suffix", fingerprint="fixture", first_confirmed_at=OLD,
                                     last_confirmed_at=NOW, check_due_at=NOW + 6 * timedelta(days=1)))
        yield factory
    finally:
        await engine.dispose()


async def _prove(sessions, start=OLD, end=CURRENT):
    from zakaz.stels_assignment import Assignment, record_assignment

    proof = Assignment(plate=PLATE, uid=UID, vehicle_code=CODE, vin=VIN, start=start, end=end,
                       source="Акт установки и журнал переносов №17")
    assert await record_assignment(sessions, proof, now=NOW)
    return proof


async def test_history_requires_independent_proof_and_never_invites_from_gps(sessions):
    ledger = MileageLedger(sessions)
    await ledger.save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    [before] = await collect_stels(sessions, NOW)
    assert before.issue and not before.estimated
    proof = await _prove(sessions)
    for intervals in (None, {(PLATE, CODE): 10000}):
        rows = await collect_stels(sessions, NOW, gearbox_intervals=intervals)
        [row] = rows
        assert not row.issue and row.estimated and row.current_km == 20240
        assert row.odometer_km == 20000 and row.gps_km == 240 and row.gps_complete
        assert [a.action for a in evaluate(rows, {}, unit="gearbox" if intervals else "engine").alerts] == ["verify"]
    report = await _stored_report(sessions, PLATE, END, False, NOW)
    assert "20240.00" in report
    from zakaz.stels_assignment import revoke_assignment

    assert await revoke_assignment(sessions, proof, now=NOW)
    [after] = await collect_stels(sessions, NOW)
    assert after.issue and not after.estimated
    async with sessions() as s:
        assert len(list(await s.scalars(select(StelsBindingPeriod)))) == 2
        assert (await s.get(StelsBindingEvidence, PLATE)).verified_since.replace(tzinfo=CURRENT.tzinfo) == CURRENT
        assert len(list(await s.scalars(select(StelsTrackVersion)))) == 1


async def test_partial_proof_cannot_make_a_complete_estimate(sessions):
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    await _prove(sessions, start=START + 12 * H)
    [row] = await collect_stels(sessions, NOW)
    assert row.issue and not row.gps_complete and row.gps_km == 120
    assert row.gps_gaps == ((START, START + 12 * H),)
    assert not evaluate([row], {}).alerts


async def test_repair_rebases_without_resetting_service_or_counting_twice(sessions):
    from zakaz.stels_recovery import load_recovery

    ledger = MileageLedger(sessions)
    await ledger.save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    await _prove(sessions)
    async with sessions.begin() as s:
        s.add(_order("021", "20.11.2026 12:00:00", 20130, "Ремонт подвески"))
    for _ in range(2):
        history = (await load_mileage_readings(sessions, now=NOW, vehicle_codes={PLATE: CODE}))[PLATE]
        recovery = await load_recovery(sessions, NOW)
        await _refresh(sessions, ledger, PLATE, UID, history, CURRENT, DAY, NOW, 0, recovery=recovery[PLATE])
        [row] = await collect_stels(sessions, NOW)
        assert row.service_km == 10000 and row.odometer_km == 20130 and row.current_km == 20250
        async with sessions() as s:
            car = await s.get(MileageVehicle, PLATE)
            assert car.gps_km == 120 and car.status == "tracked"
            assert car.services["engine"]["km"] == car.services["gearbox"]["km"] == 10000
            pairs = list(await s.scalars(select(MileageComparison).where(MileageComparison.active)
                                         .order_by(MileageComparison.measured_at)))
            unknown, pair = pairs
            assert unknown.difference_km is None and unknown.missing_days > 0
            assert pair.gps_km == 120 and pair.difference_km is None and pair.day_only


class Archive:
    def __init__(self, *, competitor=False):
        self.calls = []
        self.competitor = competitor

    async def list_objects(self):
        from zakaz.stels import StelsObject

        rows = [StelsObject(UID, VIN[-6:], PLATE)]
        if self.competitor:
            rows.append(StelsObject("another", VIN[-6:], PLATE))
        return rows

    async def positions(self, uid, start, end):
        from zakaz.stels import GpsPoint

        self.calls.append((uid, start, end))
        return [GpsPoint(START + i * H, 55.0, 37.0, True) for i in range(25) if start <= START + i * H <= end]


async def test_backfill_only_after_approval_rechecks_roster_and_is_resumable(sessions):
    from zakaz.stels_archive import backfill

    archive = Archive()
    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 0
    assert not archive.calls
    await _prove(sessions)
    competitor = Archive(competitor=True)
    with pytest.raises(ValueError):
        await backfill(sessions, competitor, PLATE, now=NOW, budget=1)
    assert not competitor.calls
    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 1
    assert len(archive.calls) == 1
    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 0
    assert len(archive.calls) == 1
    [row] = await collect_stels(sessions, NOW)
    assert row.gps_km == 0 and row.gps_complete and not evaluate([row], {}).alerts


async def test_backfill_revocation_while_waiting_does_not_save(sessions):
    from zakaz.stels_archive import backfill
    from zakaz.stels_assignment import revoke_assignment

    proof = await _prove(sessions)

    class Interrupted(Archive):
        async def positions(self, uid, start, end):
            assert await revoke_assignment(sessions, proof, now=NOW)
            return await super().positions(uid, start, end)

    with pytest.raises(ValueError):
        await backfill(sessions, Interrupted(), PLATE, now=NOW, budget=2)
    async with sessions() as session:
        assert not list(await session.scalars(select(StelsTrackVersion)))


async def test_review_distinguishes_full_path_from_proof_and_bad_register(sessions):
    from zakaz.mileage_recovery_commands import review

    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    [first] = await review(sessions, NOW, plate=PLATE)
    assert first["odometer_km"] == 20000 and first["estimate_km"] is None
    assert first["next"] == "confirm_installation" and first["day_only"]
    assert first["gaps"] == ((START, END),)
    await _prove(sessions)
    [restored] = await review(sessions, NOW)
    assert restored["estimate_km"] == 20240 and restored["next"] == "estimate_only"
    assert not restored["gaps"] and restored["gps_km"] == 240
    async with sessions.begin() as s:
        s.add(ServiceMeta(key="fleet.order_register_incomplete", value="1"))
    with pytest.raises(ValueError, match="журнал"):
        await review(sessions, NOW)


async def test_adjacent_attestations_do_not_rekey_existing_versions(sessions):
    from zakaz.stels_assignment import revoke_assignment
    from zakaz.stels_recovery import load_recovery

    left = OLD - timedelta(days=4)
    middle = OLD - timedelta(days=2)
    last = await _prove(sessions, middle, OLD)
    earlier = await _prove(sessions, left, middle)
    windows = (await load_recovery(sessions, NOW))[PLATE].prior(CURRENT)
    assert [(w.start, w.end, w.binding_since) for w in windows] == [(left, middle, left), (middle, OLD, middle)]
    assert await revoke_assignment(sessions, earlier, now=NOW)
    windows = (await load_recovery(sessions, NOW))[PLATE].prior(CURRENT)
    assert len(windows) == 1 and windows[0].binding_since == last.start


async def test_revoke_during_decision_discards_result(sessions, monkeypatch):
    from zakaz.engine_due import SourceUnavailable
    from zakaz.stels_assignment import revoke_assignment

    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    proof = await _prove(sessions)
    original = MileageLedger.distance_windows

    async def revoking(*args, **kwargs):
        result = await original(*args, **kwargs)
        await revoke_assignment(sessions, proof, now=NOW)
        return result

    monkeypatch.setattr(MileageLedger, "distance_windows", revoking)
    with pytest.raises(SourceUnavailable):
        await collect_stels(sessions, NOW)


async def test_unrelated_proof_does_not_hide_previously_trusted_history(sessions):
    from zakaz.mileage_fleet import FULL_VIN_BASIS

    async with sessions.begin() as s:
        old = await s.get(StelsBindingPeriod, (PLATE, OLD))
        old.basis = FULL_VIN_BASIS
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    before = await _stored_report(sessions, PLATE, END, False, NOW)
    assert "20240.00" in before
    await _prove(sessions, END + H, END + 3 * H)
    assert await _stored_report(sessions, PLATE, END, False, NOW) == before


async def test_prior_doc_rebase_with_time_compares_exactly_once_and_survives_repeat(sessions):
    from zakaz.stels_recovery import load_recovery

    ledger = MileageLedger(sessions)
    await ledger.save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    await _prove(sessions)
    async with sessions.begin() as s:
        s.add(_order("021", "20.11.2026 10:00:00", 20100, "Ремонт подвески"))
        s.add(_order("022", "20.11.2026 12:00:00", 20130, "Шиномонтаж"))
    recovery = (await load_recovery(sessions, NOW))[PLATE]
    history = (await load_mileage_readings(sessions, now=NOW, vehicle_codes={PLATE: CODE}))[PLATE]
    for _ in range(2):
        await _refresh(sessions, ledger, PLATE, UID, history, CURRENT, DAY, NOW, 0, recovery=recovery)
        async with sessions() as s:
            comparison = await s.get(MileageComparison, (PLATE, "1c:2026:022"))
            assert comparison.active and not comparison.day_only
            assert comparison.gps_km == 20 and comparison.difference_km == -10
            car = await s.get(MileageVehicle, PLATE)
            assert car.reading_km == 20130 and car.gps_km == 120


async def test_same_run_period_close_reuses_previously_open_key(sessions):
    from zakaz.stels_recovery import after_claim, load_recovery

    await _prove(sessions, CURRENT + timedelta(minutes=10), NOW)
    plan = (await load_recovery(sessions, NOW))[PLATE]
    assert not plan.prior(CURRENT)
    async with sessions.begin() as s:
        old = await s.get(StelsBindingPeriod, (PLATE, CURRENT))
        old.valid_to = NOW
    updated = await after_claim(sessions, plan, NOW + H)
    [window] = updated.prior(NOW + H)
    assert window.binding_since == CURRENT and window.start == CURRENT + timedelta(minutes=10)


async def test_date_only_attestation_does_not_create_proof(sessions):
    from zakaz.mileage_recovery_commands import _writer
    from zakaz.stels_assignment import Assignment, load_assignments, record_assignment

    db = sessions.kw["bind"].url.database
    from pathlib import Path
    async with _writer(Path(db)) as writer:
        with pytest.raises(ValueError):
            await record_assignment(writer, Assignment(PLATE, UID, CODE, VIN, START.replace(tzinfo=None),
                                                       END, "Неполная дата"), now=NOW)
    async with sessions() as s:
        assert not await load_assignments(s)


async def test_overlapping_extension_preserves_original_backfill_key(sessions):
    from zakaz.stels_recovery import load_recovery, measured_path

    day = DAY - timedelta(days=4)
    start, end = day_bounds(day)
    key = start - H
    await _prove(sessions, key, end + H)
    ledger = MileageLedger(sessions)
    await ledger.save_day(PLATE, UID, _track(day), checked_at=NOW, binding_since=key)
    await _prove(sessions, key - 2 * H, start + 3 * H)
    plan = (await load_recovery(sessions, NOW))[PLATE]
    span = await measured_path(ledger, PLATE, UID, start, end, CURRENT, recovery=plan, horizon=END)
    assert span.km == 240 and not span.gaps
