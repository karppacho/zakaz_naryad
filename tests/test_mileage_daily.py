import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz import mileage_daily
from zakaz.mileage_commands import _status
from zakaz.mileage_day import DayTrack, day_bounds
from zakaz.mileage_fleet import (
    MileageComparison,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsRosterRun,
    current_gps_start,
)
from zakaz.mileage_ledger import MileageLedger, StelsTrackVersion
from zakaz.one_c_search import OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument, SnapshotLine
from zakaz.stels import StelsError, StelsHttpError, StelsObject
from zakaz.stels_identity_cache import load_stels_identity_metadata
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    ServiceMeta,
)

PLATE = "А123ВС00"
UID = "stels-17"
DAY = date(2026, 11, 20)
D = timedelta(days=1)
H = timedelta(hours=1)
FIRST_RUN = day_bounds(DAY)[1] + H


def order(number, stamp, km, work):
    candidate = OrderCandidate(number, stamp, PLATE, km, reason="")
    snapshot = OneCSnapshot(
        document=SnapshotDocument(number=number, date=stamp), vehicle_display=PLATE, plate=PLATE,
        mileage=km, source_identity_verified=True,
        works=[SnapshotLine(name=work, quantity_actual=1, quantity_planned=1)],
    )
    return FleetOrderRow(
        plate=PLATE, number=number, order_date=stamp,
        summary=TypeAdapter(OrderCandidate).dump_json(candidate).decode(),
        snapshot=snapshot.model_dump(mode="json"),
    )


class StelsStub:
    def __init__(self):
        self.objects = [StelsObject(UID, PLATE, PLATE)]
        self.calls = []
        self.unavailable = {}

    async def list_objects(self):
        return self.objects

    async def track(self, uid, day, *, now):
        self.calls.append((uid, day))
        mode = self.unavailable.get(day)
        if mode == "error":
            raise StelsError("Temporary server failure")
        if mode == "empty":
            return DayTrack(day, (), 0, None, None, "no_data")
        start, end = day_bounds(day)
        hourly = [int((start + i * H).timestamp() * 1000) for i in range(25)]
        segments = tuple((a, b, 10.0) for a, b in zip(hourly, hourly[1:]))
        return DayTrack(day, segments, 25, start, end, "complete")


@pytest.fixture
async def pilot(tmp_path, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path / 'daily.db'}"
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
        async with sessions.begin() as session:
            session.add(CurrentFleetVehicleRow(code="V17", registration=PLATE, model="Test", plate=PLATE))
            session.add(order("10", "20.11.2026 12:00:00", 10000, "ТО ДВС"))
        await mileage_daily.confirm_stels_installation(
            sessions, PLATE, "V17", UID, effective_at=day_bounds(DAY)[0], basis="Установка №17",
            now=FIRST_RUN - H,
        )
        client = StelsStub()
        monkeypatch.setattr(mileage_daily, "fetch_day", StelsStub.track)
        yield sessions, client
    finally:
        await engine.dispose()


async def projection(sessions):
    async with sessions() as session:
        return await session.get(MileageVehicle, PLATE)


async def test_auto_identity_survives_weekly_recheck_and_pauses_gps_on_change(pilot):
    sessions, client = pilot
    plate, uid, vin = "В456ЕК00", "tracker-vin", "XTA210990X1234567"
    async with sessions.begin() as s:
        s.add(CurrentFleetVehicleRow(code="V18", registration=plate, model="Test", plate=plate))
        candidate = OrderCandidate("18", "20.11.2026 10:00:00", plate, 23450)
        s.add(FleetOrderRow(plate=plate, number=candidate.number, order_date=candidate.date, vin=vin,
                            summary=TypeAdapter(OrderCandidate).dump_json(candidate).decode()))
    client.objects.append(StelsObject(uid, "ВИН 234567", plate))
    for day in range(8):
        now = FIRST_RUN + day * D
        await mileage_daily.run_daily(sessions, client, now=now)
        async with sessions() as s:
            row = await load_stels_identity_metadata(s, plate)
            assert row.vin == vin and row.first_confirmed_at == FIRST_RUN.replace(tzinfo=None)
            confirmed = FIRST_RUN if day < 7 else now
            assert row.last_confirmed_at == confirmed.replace(tzinfo=None)
            assert row.check_due_at == (confirmed + 7 * D).replace(tzinfo=None)
            evidence = await s.get(StelsBindingEvidence, plate)
            assert evidence.verified_since == FIRST_RUN.replace(tzinfo=None)
            assert uid not in (await s.get(StelsRosterRun, 1)).unregistered_uids
    client.calls.clear()
    client.objects[-1] = StelsObject(uid, "ВИН 234567", "В999ЕК00")
    conflict_at = now + H
    await mileage_daily.run_daily(sessions, client, now=conflict_at)
    assert all(track_uid != uid for track_uid, day in client.calls)
    async with sessions() as s:
        cached = await load_stels_identity_metadata(s, plate)
        assert cached.paused_at == conflict_at.replace(tzinfo=None)
        saved = await s.get(MileageVehicle, plate)
        assert saved.uid == uid and saved.status == "binding_review"
        assert uid in (await s.get(StelsRosterRun, 1)).unregistered_uids
        period = (await s.scalars(select(StelsBindingPeriod).where(StelsBindingPeriod.plate == plate))).one()
        assert period.valid_from == FIRST_RUN.replace(tzinfo=None)
        assert period.valid_to == now.replace(tzinfo=None)
    resumed = conflict_at + H
    client.objects[-1] = StelsObject(uid, "ВИН 234567", plate)
    await mileage_daily.run_daily(sessions, client, now=resumed)
    async with sessions() as s:
        cached = await load_stels_identity_metadata(s, plate)
        assert cached.first_confirmed_at == FIRST_RUN.replace(tzinfo=None)
        assert cached.paused_at is None
        evidence = await s.get(StelsBindingEvidence, plate)
        assert evidence.verified_since == resumed.replace(tzinfo=None)


async def test_restart_after_long_outage_retains_history_and_reopens_without_backdating(pilot):
    sessions, client = pilot
    await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
    first = await projection(sessions)
    assert (first.reading_km, first.gps_km, first.through) == (10000, 120, DAY)

    engine = sessions.kw["bind"]
    await engine.dispose()
    reopened = create_async_engine(engine.url)
    try:
        sessions = async_sessionmaker(reopened, expire_on_commit=False)
        client = StelsStub()
        restarted_at = FIRST_RUN + 3 * D
        await mileage_daily.run_daily(sessions, client, now=restarted_at)
        after = await projection(sessions)
        assert not client.calls
        assert after.through == DAY + 3 * D and after.gps_km is None
        await mileage_daily.run_daily(sessions, client, now=restarted_at + D)
        after = await projection(sessions)
        assert (after.through, after.status, after.gps_km, after.missing_days) == (DAY + 4 * D, "partial", 230, 0)
        async with sessions() as session:
            tracks = (await session.scalars(select(StelsTrackVersion))).all()
            assert {(r.uid, r.day) for r in tracks} == {(UID, DAY), (UID, DAY + 4 * D)}
            periods = (await session.scalars(select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from))).all()
            assert len(periods) == 2 and periods[0].valid_to is not None and periods[1].valid_to is None
        client.calls.clear()
        await mileage_daily.run_daily(sessions, client, now=restarted_at + D + H)
        assert not client.calls
        assert (await projection(sessions)).gps_km == 230
    finally:
        await reopened.dispose()


async def test_late_midday_service_rebases_distance_preserving_engine_and_one_comparison(pilot):
    sessions, client = pilot
    now = FIRST_RUN + D
    await mileage_daily.run_daily(sessions, client, now=now)
    assert (await projection(sessions)).gps_km == 360
    async with sessions.begin() as session:
        session.add(order("11", "21.11.2026 15:30:00", 10290, "ТО АКПП"))
    client.calls.clear()
    for offset in (H, 2 * H):
        await mileage_daily.run_daily(sessions, client, now=now + offset)
    assert not client.calls
    vehicle = await projection(sessions)
    assert (vehicle.status, vehicle.reading_km, vehicle.gps_km) == ("tracked", 10290, 85)
    assert {unit: (value["document"], value["km"]) for unit, value in vehicle.services.items()} == {
        "engine": ("1c:2026:10", 10000), "gearbox": ("1c:2026:11", 10290),
    }
    async with sessions() as session:
        comparison = (await session.scalars(select(MileageComparison))).one()
        assert comparison.active and comparison.units == ["gearbox"]
        assert (comparison.start_id, comparison.end_id) == ("1c:2026:10", "1c:2026:11")
        assert (comparison.start_km, comparison.end_km, comparison.gps_km) == (10000, 10290, 275)
        assert comparison.difference_km == -15
        assert (comparison.missing_days, comparison.partial_days) == (0, 0)


async def test_empty_fleet_reply_keeps_last_successful_vehicle_state(pilot):
    sessions, client = pilot
    await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
    before = await projection(sessions)
    client.objects = []
    with pytest.raises(StelsError):
        await mileage_daily.run_daily(sessions, client, now=FIRST_RUN + D)
    after = await projection(sessions)
    assert (after.status, after.checked_at, after.gps_km) == (before.status, before.checked_at, before.gps_km)


async def test_one_forbidden_tracker_does_not_stop_other_vehicles(pilot, monkeypatch):
    sessions, client = pilot
    other = "В456АА00"
    async with sessions.begin() as session:
        session.add(CurrentFleetVehicleRow(code="V18", registration=other, model="Test", plate=other))
    await mileage_daily.confirm_stels_installation(
        sessions, other, "V18", "other-tracker", effective_at=day_bounds(DAY)[0],
        basis="Установка №18", now=FIRST_RUN - H,
    )
    client.objects.append(StelsObject("other-tracker", other, other))

    async def limited(client, uid, day, *, now):
        if uid == UID:
            raise StelsHttpError(403)
        return await client.track(uid, day, now=now)

    monkeypatch.setattr(mileage_daily, "fetch_day", limited)
    stats = await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
    assert (stats["vehicles"], stats["errors"], stats["stored"]) == (2, 1, 1)
    async with sessions() as session:
        track = (await session.scalars(select(StelsTrackVersion))).one()
        assert (track.plate, track.km) == (other, 240)


@pytest.mark.parametrize(("failure", "expected_status"), [("empty", "partial"), ("error", "stels_error")])
async def test_late_telemetry_recovers_an_empty_day_or_failed_request(pilot, failure, expected_status):
    sessions, client = pilot
    client.unavailable[DAY] = failure
    await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
    vehicle = await projection(sessions)
    assert (vehicle.status, vehicle.gps_km, vehicle.missing_days) == (expected_status, None, 1)
    client.unavailable.clear()
    client.calls.clear()
    await mileage_daily.run_daily(sessions, client, now=FIRST_RUN + D)
    assert (UID, DAY) in client.calls
    vehicle = await projection(sessions)
    assert (vehicle.status, vehicle.gps_km, vehicle.missing_days) == ("tracked", 360, 0)


@pytest.mark.parametrize("conflict", ["changed_uid", "two_trackers", "two_one_c_cards", "conflicting_labels"])
async def test_changed_or_ambiguous_binding_preserves_verified_history(pilot, conflict):
    sessions, client = pilot
    await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
    client.calls.clear()
    if conflict == "changed_uid":
        client.objects = [StelsObject("replacement", PLATE)]
    elif conflict == "two_trackers":
        client.objects.append(StelsObject("replacement", PLATE))
    elif conflict == "conflicting_labels":
        client.objects = [StelsObject(UID, PLATE, "О111ХХ00")]
    else:
        async with sessions.begin() as session:
            session.add(CurrentFleetVehicleRow(code="V18", registration=PLATE, model="Other", plate=PLATE))
    result = await mileage_daily.run_daily(sessions, client, now=FIRST_RUN + D)
    assert result["binding_review"] == 1 and not client.calls
    vehicle = await projection(sessions)
    assert (vehicle.status, vehicle.uid, vehicle.vehicle_code) == ("binding_review", UID, "V17")
    assert (vehicle.through, vehicle.reading_km, vehicle.gps_km) == (DAY, 10000, 120)
    async with sessions() as session:
        saved = (await session.scalars(select(StelsTrackVersion))).one()
        assert (saved.uid, saved.day, saved.km) == (UID, DAY, 240)


async def test_manual_transfer_closes_old_period_and_waits_for_current_roster(pilot):
    sessions, client = pilot
    other = "В456АА00"
    await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
    async with sessions.begin() as s:
        s.add(CurrentFleetVehicleRow(code="V18", registration=other, model="Other", plate=other))
    start, end = day_bounds(DAY)
    effective = start + 12 * H
    now = FIRST_RUN + H
    args = dict(effective_at=effective, basis="Акт установки 18", now=now)
    with pytest.raises(ValueError, match="предыдущего"):
        await mileage_daily.confirm_stels_installation(sessions, other, "V18", UID, **args)
    with pytest.raises(ValueError, match="время и основание"):
        await mileage_daily.confirm_stels_installation(
            sessions, other, "V18", UID, effective_at=now + H, basis="Акт установки 18",
            now=now, previous_plate=PLATE,
        )
    for _ in range(2):
        await mileage_daily.confirm_stels_installation(sessions, other, "V18", UID, previous_plate=PLATE, **args)

    async with sessions() as s:
        rows = (await s.scalars(select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from))).all()
        assert len(rows) == 2 and rows[0].valid_to == effective.replace(tzinfo=None)
        target = await s.get(MileageVehicle, other)
        assert target.status == "pending" and target.gps_km is None

    client.calls.clear()
    client.objects = [StelsObject(UID, other, other), StelsObject("replacement", PLATE, PLATE)]
    result = await mileage_daily.run_daily(sessions, client, now=now + H)
    assert result["binding_review"] == 1
    assert client.calls == [(UID, DAY)]
    assert (await projection(sessions)).uid is None

    ledger = MileageLedger(sessions)
    old = await ledger.distance(PLATE, UID, start, end, binding_since=start, binding_until=effective)
    new = await ledger.distance(other, UID, start, end, binding_since=effective)
    assert (old.km, new.km) == (120, 120)


async def test_interrupted_claim_keeps_the_last_confirmed_binding_period(pilot):
    sessions, client = pilot
    await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
    start, _ = day_bounds(DAY)
    interrupted = FIRST_RUN + H
    assert await mileage_daily._claim(
        sessions, PLATE, "V17", UID, DAY, interrupted, "", present=True,
        binding_verified=True, save_evidence=True, save_period=True,
    ) == start
    async with sessions() as session:
        vehicle = await session.get(MileageVehicle, PLATE)
        evidence = await session.get(StelsBindingEvidence, PLATE)
        marker = await session.get(StelsRosterRun, 1)
        assert current_gps_start(vehicle, evidence, marker, interrupted) is None
        assert evidence.verified_at == FIRST_RUN.replace(tzinfo=None)
    recovered = interrupted + H
    await mileage_daily.run_daily(sessions, client, now=recovered)
    async with sessions() as session:
        period = (await session.scalars(select(StelsBindingPeriod))).one()
        assert period.valid_from == start.replace(tzinfo=None) and period.valid_to is None
        vehicle = await session.get(MileageVehicle, PLATE)
        evidence = await session.get(StelsBindingEvidence, PLATE)
        marker = await session.get(StelsRosterRun, 1)
        assert current_gps_start(vehicle, evidence, marker, recovered) == start
        assert vehicle.gps_km == 120


@pytest.mark.parametrize("module", ["zakaz.mileage_daily", "zakaz.mileage_fleet"])
def test_mileage_modules_can_be_cold_imported(module):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"], cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")}, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


async def test_daily_stores_disputed_fields_and_status_keeps_1c_and_legacy_coverage_separate(pilot):
    sessions, client = pilot
    archived_day = DAY + 2 * D
    old_track = await client.track(UID, archived_day, now=FIRST_RUN + 2 * D)
    await MileageLedger(sessions).save_day(PLATE, UID, old_track, checked_at=FIRST_RUN + 2 * D)
    async with sessions.begin() as s:
        old_projection = await s.get(MileageVehicle, PLATE)
        old_projection.reading_km = 99_999
        old_projection.gps_km = 3456
    client.calls.clear()
    client.objects = [
        StelsObject(UID, PLATE, "Чужая метка О111ХХ00", "произвольная строка"),
        StelsObject("label-only", "", "А123ВС00"),
    ]
    result = await mileage_daily.run_daily(sessions, client, now=FIRST_RUN + 3 * D)
    assert result["binding_review"] == 2 and not client.calls
    record = await projection(sessions)
    assert "В поле госномера А123ВС00. В названии О111ХХ00." in record.detail
    assert "В поле госномера номер не указан. В названии А123ВС00." in record.detail
    assert "произвольная строка" not in record.detail
    path = Path(sessions.kw["bind"].url.database)
    report = "\n".join(await _status(path, PLATE))
    assert "Последний документированный одометр 1С — 10000 км, 20.11.2026 12:00 МСК." in report
    assert "Пропущено 2 суток, частичных 0." in report
    assert "99_999" not in report and "99999" not in report and "3456" not in report
    assert "Расчётный пробег:" not in report
