import asyncio
from datetime import date, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz import engine_due_stels, mileage_daily
from zakaz.config import Settings
from zakaz.domain import Draft, WorkLine
from zakaz.engine_due import SourceUnavailable, evaluate
from zakaz.engine_due_stels import collect_stels
from zakaz.fleet_store import HistoryStore
from zakaz.maintenance_monitor import match_objects, verified_object_bindings
from zakaz.mileage_day import DayTrack, day_bounds
from zakaz.mileage_fleet import (
    GPS_BINDING_ISSUE,
    ROSTER_BASIS,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsIdentityRun,
    StelsRosterRun,
    has_stels_binding_evidence,
)
from zakaz.mileage_ledger import MileageLedger
from zakaz.one_c_fill import PLAN, TEST_REASON_PREFIX, prepare_fill
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument, SnapshotLine
from zakaz.stels import StelsObject
from zakaz.stels_identity_cache import EVIDENCE_CHANGED, OFFICIAL_PLATE
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    DraftRow,
    FillJobRow,
    FleetOrderRow,
    OilVehicleRow,
    ServiceMeta,
    VehicleHistoryRow,
)

PLATE = "А123ВС00"
OTHER = "А124ВС00"
CARD = "fleet-a"
UID = "tracker-a"
DAY = date(2026, 11, 20)
NOW = day_bounds(DAY)[1] + timedelta(hours=12)


def _order(number, stamp, km, *, work=None, reason="", verified=True, card=None, vin=None, vin_conflict=False):
    candidate = OrderCandidate(number, stamp, PLATE, km, reason=reason)
    doc = OneCSnapshot(document=SnapshotDocument(number=number, date=stamp), vehicle_display=PLATE,
                        plate=PLATE, mileage=km, source_identity_verified=verified,
                        works=[SnapshotLine(name=work, quantity_actual=1)] if work else [])
    return FleetOrderRow(plate=PLATE, number=number, order_date=stamp, snapshot=doc.model_dump(mode="json"),
                         summary=TypeAdapter(OrderCandidate).dump_json(candidate).decode(),
                         vehicle_code=card, vin=vin, vin_conflict=vin_conflict)


async def _seed(sessions, *, km=20_000, service_reason="", service_verified=True, vin=None):
    async with sessions.begin() as s:
        s.add(CurrentFleetVehicleRow(code=CARD, registration=PLATE, plate=PLATE, model="Car"))
        s.add(VehicleHistoryRow(plate=PLATE, checked_at=NOW))
        s.add(_order("001", "01.11.2026", 10_000, work="ТО ДВС", reason=service_reason,
                     verified=service_verified, vin=vin))
        s.add(_order("020", "19.11.2026", km, vin=vin))


def _track(day, km, mode):
    start, end = day_bounds(day)
    if mode == "no_data":
        return DayTrack(day, (), 0, None, None, mode)
    last = end if mode == "complete" else start + (end - start) / 2
    fixes = ((int(start.timestamp() * 1_000), int(last.timestamp() * 1_000), km),)
    return DayTrack(day, fixes, 2, start, last, mode)


async def _register(sessions, *, checked=NOW, day=DAY, status="tracked", seen=True, verified=True,
                    verified_since=day_bounds(DAY)[0], uid=UID, code=CARD, basis=ROSTER_BASIS):
    async with sessions.begin() as s:
        s.add(MileageVehicle(plate=PLATE, checked_at=checked, status=status, since=DAY,
                             through=day, uid=uid, vehicle_code=code))
        s.add(StelsBindingEvidence(plate=PLATE, seen_at=checked if seen else None,
                                  verified_at=checked if verified else None, verified_since=verified_since))
        s.add(StelsRosterRun(id=1, checked_at=checked, unregistered_uids=[]))
        if basis is not None and uid and code and verified_since is not None:
            s.add(StelsBindingPeriod(plate=PLATE, uid=uid, vehicle_code=code,
                                     valid_from=verified_since, basis=basis))


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stels.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.parametrize(("gps_km", "expected"), [(1.99, []), (2, ["verify"])])
async def test_gearbox_overrun_requires_its_own_service_and_distinguishes_gps(sessions, gps_km, expected):
    async with sessions.begin() as s:
        s.add(CurrentFleetVehicleRow(code=CARD, registration=PLATE, plate=PLATE, model="Car"))
        s.add(VehicleHistoryRow(plate=PLATE, checked_at=NOW))
        s.add(_order("001", "01.06.2026", 10_000, work="ТО КПП"))
        s.add(_order("020", "19.11.2026", 49_999, work="ТО ДВС"))
    await _register(sessions)
    ledger = MileageLedger(sessions)
    await ledger.save_day(PLATE, UID, _track(DAY, gps_km, "complete"), checked_at=NOW,
                          binding_since=day_bounds(DAY)[0])

    readings = await collect_stels(sessions, NOW, gearbox_intervals={(PLATE, CARD): 40_000})
    digest = evaluate(readings, {}, unit="gearbox")
    assert not digest.review
    assert [(alert.service_km, alert.action) for alert in digest.alerts] == [(10_000, action) for action in expected]


@pytest.mark.parametrize(("km", "mode", "status", "expected"), [
    (149.99, "complete", "tracked", "clear"),
    (150, "complete", "tracked", "verify"),
    (150, "partial", "partial", "verify"),
    (149.99, "partial", "partial", "review"),
    (0, "no_data", "partial", "review"),
    (0, None, "stels_error", "review"),
])
async def test_daily_distance_handles_full_partial_and_missing_days(sessions, km, mode, status, expected):
    await _seed(sessions)
    await _register(sessions, status=status)
    if mode:
        await MileageLedger(sessions).save_day(
            PLATE, UID, _track(DAY, km, mode), checked_at=NOW, binding_since=day_bounds(DAY)[0],
        )
    rows = await collect_stels(sessions, NOW)
    [reading] = rows
    assert (reading.vehicle_key, reading.service_id, reading.service_km) == ("1c:fleet-a", "1c:2026:001", 10_000)
    digest = evaluate(rows, {})
    assert digest.coverage["stels"] == (1, int(expected == "review"))
    if expected == "verify":
        assert [(a.action, a.current_km, a.overrun_km) for a in digest.alerts] == [("verify", 20_150, 150)]
    else:
        assert not digest.alerts
    assert bool(reading.issue) == (expected == "review")


@pytest.mark.parametrize("status", ["partial", "reading_review", "awaiting_reading", "stels_error"])
async def test_documented_odometer_at_threshold_invites_without_gps(sessions, status):
    await _seed(sessions, km=20_150)
    await _register(sessions, status=status, day=None)
    [reading] = await collect_stels(sessions, NOW)
    assert reading.one_c_date == "2026-11-19"
    digest = evaluate([reading], {})
    assert [(a.action, a.current_km, a.overrun_km) for a in digest.alerts] == [("invite", 20_150, 150)]


@pytest.mark.parametrize("unit", ["engine", "gearbox"])
@pytest.mark.parametrize("case", ["missing_evidence", "missing_period", "pending", "binding_review"])
async def test_high_1c_odometer_does_not_override_an_unconfirmed_stels_binding(sessions, unit, case):
    kwargs = {"gearbox_intervals": {(PLATE, CARD): 10_000}} if unit == "gearbox" else {}
    await _seed(sessions, km=20_150, service_reason="ТО ДВС + АКПП")
    await _register(sessions, status=case if case in {"pending", "binding_review"} else "tracked",
                    verified=case != "missing_evidence", basis=None if case == "missing_period" else ROSTER_BASIS)
    [reading] = await collect_stels(sessions, NOW, **kwargs)
    assert reading.vehicle_key == f"1c:{CARD}" and reading.issue
    assert not evaluate([reading], {}, unit=unit).alerts


@pytest.mark.parametrize(("conflict", "allowed"), [
    ("wrong_uid", False), ("wrong_code", False), ("wrong_start", False), ("clock_mismatch", False),
    ("unregistered", False), ("uid_claim", False), ("code_claim", False), ("second_open", False),
    ("overlap", False), ("touching", True), ("normalized_code", True),
])
async def test_stels_period_must_match_and_have_one_owner(sessions, conflict, allowed):
    await _seed(sessions)
    await _register(sessions)
    start = day_bounds(DAY)[0]
    async with sessions.begin() as s:
        period = await s.get(StelsBindingPeriod, (PLATE, start))
        if conflict == "wrong_uid":
            period.uid = "other-uid"
        elif conflict in {"wrong_code", "normalized_code"}:
            period.vehicle_code = "other-code" if conflict == "wrong_code" else f" {CARD} "
        elif conflict == "wrong_start":
            period.valid_from -= timedelta(hours=1)
        elif conflict == "clock_mismatch":
            (await s.get(StelsBindingEvidence, PLATE)).verified_at -= timedelta(minutes=1)
        elif conflict == "unregistered":
            (await s.get(StelsRosterRun, 1)).unregistered_uids = [UID]
        elif conflict in {"uid_claim", "code_claim"}:
            s.add(MileageVehicle(plate=OTHER, uid=UID if conflict == "uid_claim" else "other-uid",
                                 vehicle_code=f" {CARD} " if conflict == "code_claim" else "other-code",
                                 since=DAY, checked_at=NOW, status="binding_review"))
        else:
            end = {"second_open": None, "overlap": start + timedelta(seconds=1), "touching": start}[conflict]
            s.add(StelsBindingPeriod(plate=OTHER, uid=UID, vehicle_code="other-code",
                                     valid_from=start - timedelta(days=1), valid_to=end, basis=ROSTER_BASIS))
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY, 200, "partial"), checked_at=NOW,
                                           binding_since=start)
    rows = await collect_stels(sessions, NOW)
    reading = next(row for row in rows if row.plate == PLATE)
    assert reading.vehicle_key == f"1c:{CARD}" and reading.one_c_date is None
    assert reading.issue == (None if allowed else GPS_BINDING_ISSUE)
    assert [a.action for a in evaluate(rows, {}).alerts] == (["verify"] if allowed else [])


@pytest.mark.parametrize(("km", "identified", "expected"), [(20_000, True, []), (20_150, True, ["invite"]),
                                                            (20_150, False, [])])
async def test_verified_car_does_not_inherit_legacy_gps_or_lose_independent_odometer(sessions, km, identified, expected):
    vin = "XTA219010N1234567"
    await _seed(sessions, km=km, vin=vin if identified else None)
    store = HistoryStore(sessions)
    card = FleetVehicle(CARD, PLATE, "Car", "1111111111", vin)
    for base in ("Alpha", "Beta", "Gamma"):
        await store.replace_current_fleet((card,), started_at=NOW, base=base)
    await _register(sessions, basis=mileage_daily.AUTO_IDENTITY_BASIS)
    async with sessions.begin() as s:
        s.add(StelsIdentityCache(plate=PLATE, uid=UID, vehicle_code=CARD, vin=vin,
                                 source="stels_vin_suffix", fingerprint="fixture",
                                 first_confirmed_at=NOW - timedelta(days=7), last_confirmed_at=NOW - timedelta(days=1),
                                 check_due_at=NOW + timedelta(days=6)))
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY, 200, "complete"), checked_at=NOW,
                                           binding_since=day_bounds(DAY)[0])
    rows = await collect_stels(sessions, NOW)
    assert [a.action for a in evaluate(rows, {}).alerts] == expected
    assert not rows[0].estimated
    if not expected:
        assert rows[0].issue


@pytest.mark.parametrize("case", [
    "missing", "paused", "expired", "different_vin", "valid_full_vin", "suffix_without_all_bases",
    "suffix_unique", "suffix_conflict", "official_with_paused_cache", "roster_to_auto_suffix",
    "roster_to_auto_expired", "roster_to_auto_unknown", "auto_to_roster",
    "roster_to_auto_spaced", "roster_to_auto_old_check", "roster_to_auto_duplicate",
    "auto_to_roster_wrong_vin", "auto_to_roster_unverified", "auto_to_roster_other_pause",
])
async def test_automatic_period_requires_current_matching_vin_confirmation(sessions, case):
    vin = "XTA219010N1234567"
    await _seed(sessions, km=20_150, vin=vin)
    store = HistoryStore(sessions)
    card = FleetVehicle(code=CARD, registration=PLATE, model="Car", registration_certificate="1111111111", vin=vin)
    await store.replace_current_fleet((card,), started_at=NOW)
    if case in {"suffix_unique", "suffix_conflict"}:
        await store.replace_current_fleet((card,), started_at=NOW, base="Beta")
        other = FleetVehicle(code="other", registration=OTHER, model="Car", registration_certificate="1111111112",
                             vin="XTA219010N2234567")
        await store.replace_current_fleet((card, other) if case == "suffix_conflict" else (card,),
                                          started_at=NOW, base="Gamma")
    old_roster_basis = case == "official_with_paused_cache" or case.startswith("roster_to_auto")
    await _register(sessions, basis=ROSTER_BASIS if old_roster_basis else mileage_daily.AUTO_IDENTITY_BASIS,
                    verified=case != "auto_to_roster_unverified")
    if case != "missing":
        source = "stels_full_vin"
        if case.startswith("suffix_") or case in {"roster_to_auto_suffix", "roster_to_auto_spaced", "auto_to_roster"}:
            source = "stels_vin_suffix"
        elif case == "roster_to_auto_unknown":
            source = "unknown"
        pause_reason = None
        if case == "official_with_paused_cache" or case.startswith("auto_to_roster"):
            pause_reason = OFFICIAL_PLATE
        if case in {"paused", "auto_to_roster_other_pause"}:
            pause_reason = EVIDENCE_CHANGED
        async with sessions.begin() as s:
            entry = dict(
                plate=PLATE, uid=UID,
                vin="XTA219010N1234568" if case in {"different_vin", "auto_to_roster_wrong_vin"} else vin,
                source=source, fingerprint="fixture", first_confirmed_at=NOW - timedelta(days=7),
                last_confirmed_at=NOW - timedelta(days=7 if case == "roster_to_auto_old_check" else 1),
                check_due_at=NOW if case in {"expired", "roster_to_auto_expired", "auto_to_roster"} else NOW + timedelta(days=6),
                paused_at=NOW if pause_reason else None, pause_reason=pause_reason,
            )
            if case != "roster_to_auto_spaced":
                s.add(StelsIdentityCache(**entry, vehicle_code=CARD))
            if case in {"roster_to_auto_spaced", "roster_to_auto_duplicate"}:
                s.add(StelsIdentityCache(**entry, vehicle_code=f" {CARD} "))
    [reading] = await collect_stels(sessions, NOW)
    assert reading.vehicle_key == f"1c:{CARD}"
    allowed = case in {"official_with_paused_cache", "valid_full_vin", "suffix_unique", "auto_to_roster"}
    assert [a.action for a in evaluate([reading], {}).alerts] == (["invite"] if allowed else [])
    assert bool(reading.issue) != allowed
    if case in {"suffix_without_all_bases", "suffix_conflict", "roster_to_auto_suffix"}:
        assert "не подтверждена по всем трём базам" in reading.issue


@pytest.mark.parametrize(("changes", "key", "message"), [
    ({"seen": False}, "1c:", "не подтверждена"),
    ({"day": DAY - timedelta(days=1)}, "1c:", "последние завершённые сутки"),
    ({"status": "binding_review", "verified": False}, "1c:", "трекером"),
    ({"verified_since": NOW}, "1c:", "ещё нет"),
    ({"code": "former-card"}, "1c:", "карточки"),
])
async def test_old_missing_or_disputed_bindings_are_reported(sessions, changes, key, message):
    await _seed(sessions)
    await _register(sessions, **changes)
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY, 200, "complete"), checked_at=NOW)
    [reading] = await collect_stels(sessions, NOW)
    assert reading.vehicle_key.startswith(key)
    assert message in reading.issue


@pytest.mark.parametrize("kind", ["test_service", "unverified", "new_service_request", "vin", "card", "duplicate_card"])
async def test_service_requires_a_verified_official_order_for_the_correct_car(sessions, kind):
    await _seed(sessions, km=20_150, service_reason=TEST_REASON_PREFIX if kind == "test_service" else "",
                service_verified=kind != "unverified")
    await _register(sessions)
    async with sessions.begin() as s:
        if kind == "new_service_request":
            s.add(_order("021", "20.11.2026 10:00:00", 20_150, reason="ТО ДВС"))
        elif kind == "vin":
            s.add(_order("021", "20.11.2026 10:00:00", 20_150, vin_conflict=True))
        elif kind == "card":
            s.add(_order("021", "20.11.2026 10:00:00", 20_150, card="another-1c-card"))
        elif kind == "duplicate_card":
            s.add(CurrentFleetVehicleRow(code="duplicate", registration=PLATE, plate=PLATE, model="Car"))
    digest = evaluate(await collect_stels(sessions, NOW), {})
    assert not digest.alerts
    assert digest.coverage["stels"] == (1, 1)


async def test_empty_registry_is_distinct_from_no_overrun(sessions):
    with pytest.raises(SourceUnavailable, match="сбора СТЕЛС"):
        await collect_stels(sessions, NOW)


async def test_wholly_stale_registry_can_be_retried_and_one_stale_car_is_still_counted(sessions):
    await _seed(sessions)
    await _register(sessions, checked=NOW - timedelta(hours=17))
    with pytest.raises(SourceUnavailable, match="сегодня ещё не обновлялся"):
        await collect_stels(sessions, NOW)
    async with sessions.begin() as s:
        s.add(MileageVehicle(plate=OTHER, checked_at=NOW, since=DAY, status="binding_review"))
        s.add(StelsBindingEvidence(plate=OTHER, seen_at=NOW))
    with pytest.raises(SourceUnavailable, match="ещё выполняется"):
        await collect_stels(sessions, NOW)
    async with sessions.begin() as s:
        marker = await s.get(StelsRosterRun, 1)
        marker.checked_at = NOW
    rows = {r.plate: r for r in await collect_stels(sessions, NOW)}
    assert rows[PLATE].vehicle_key == f"1c:{CARD}"
    assert "Просрочен" in rows[PLATE].issue
    assert "карточки" in rows[OTHER].issue


async def test_history_of_two_vins_cannot_be_joined_through_one_plate(sessions):
    async with sessions.begin() as s:
        s.add(CurrentFleetVehicleRow(code=CARD, registration=PLATE, plate=PLATE, model="Car"))
        s.add(VehicleHistoryRow(plate=PLATE, checked_at=NOW))
        s.add(_order("001", "01.11.2026", 10_000, work="ТО ДВС", vin="XW8ZZZ61ZGG123456", card=CARD))
        s.add(_order("020", "19.11.2026", 20_150, vin="XW8ZZZ61ZGG654321"))
    await _register(sessions)
    [reading] = await collect_stels(sessions, NOW)
    assert reading.issue == "У заказов 1С с этим госномером разные VIN"
    assert not evaluate([reading], {}).alerts


@pytest.mark.parametrize(("certificate", "message"), [
    ("2222222222", "СТС в подтверждении заказа и текущей карточке 1С различаются"),
    ("1111111111", "У заказов 1С с этим госномером разные VIN"),
])
async def test_old_order_evidence_cannot_rebind_the_same_card_code_to_a_different_car(sessions, certificate, message):
    async with sessions.begin() as s:
        s.add(CurrentFleetVehicleRow(code=CARD, registration=PLATE, plate=PLATE, model="Car",
                                     registration_certificate=certificate))
        # A stale oil configuration must not override the active certificate.
        s.add(OilVehicleRow(code=CARD, plate=PLATE, registration_certificate="1111111111", model="Car", gearbox=""))
        s.add(VehicleHistoryRow(plate=PLATE, checked_at=NOW))
        service = _order("001", "01.11.2026", 10_000, work="ТО ДВС", card=CARD)
        service.vehicle_match_evidence = {"basis": "master_full_vin", "sts": "1111111111",
                                          "master_vin": "XW8ZZZ61ZGG123456", "source": "Alpha"}
        s.add_all([service, _order("020", "19.11.2026", 20_150, vin="XW8ZZZ61ZGG654321", card=CARD)])
    await _register(sessions)
    [reading] = await collect_stels(sessions, NOW)
    assert message in reading.issue
    assert not evaluate([reading], {}).alerts


async def test_local_write_mode_does_not_hide_an_official_service_from_stels(sessions):
    await _seed(sessions)
    await _register(sessions)
    draft = Draft(plate=PLATE, source_date=DAY, mileage=20_150,
                  works=[WorkLine(name="Диагностика", quantity=1, price=100, amount=100)], total=100)
    plan = prepare_fill(draft, now=NOW, test_save=True)
    async with sessions.begin() as s:
        s.add(DraftRow(id="draft", batch_id="batch", content=draft.model_dump(mode="json"), version=1,
                       created_at=NOW, updated_at=NOW))
        s.add(FillJobRow(owner_id=1, draft_id="draft", version=1, state="done", attempt=1, detail="",
                         pending_notice=False, queued_at=NOW, updated_at=NOW, mode="test_save", save_key="test-key",
                         saved_number="021", prepared_plan=PLAN.dump_python(plan, mode="json")))
        s.add(_order("021", "20.11.2026 10:00:00", 20_150, reason="ТО ДВС"))
    [reading] = await collect_stels(sessions, NOW)
    assert reading.current_km == reading.service_km == 20_150
    assert reading.service_id == "1c:2026:021"
    assert not evaluate([reading], {}).alerts


async def test_new_identity_check_needs_a_completed_roster(sessions):
    await _register(sessions)
    async with sessions.begin() as s:
        s.add(StelsIdentityRun(id=1, checked_at=NOW + timedelta(minutes=1)))
    with pytest.raises(SourceUnavailable, match="ещё выполняется"):
        await collect_stels(sessions, NOW + timedelta(hours=1))


@pytest.mark.parametrize("real_claim", [False, True])
async def test_new_roster_claim_during_calculation_disallows_sending(sessions, monkeypatch, real_claim):
    await _seed(sessions, km=20_150)
    await _register(sessions)
    strict_history = engine_due_stels.load_mileage_readings

    async def concurrent_run(*args, **kwargs):
        histories = await strict_history(*args, **kwargs)
        async with sessions.begin() as s:
            if real_claim:
                vehicle = await s.get(MileageVehicle, PLATE)
                vehicle.checked_at = NOW + timedelta(minutes=1)
            else:
                s.add(StelsIdentityRun(id=1, checked_at=NOW + timedelta(minutes=1)))
        return histories

    monkeypatch.setattr(engine_due_stels, "load_mileage_readings", concurrent_run)
    with pytest.raises(SourceUnavailable, match="во время расчёта"):
        await collect_stels(sessions, NOW + timedelta(hours=1))


@pytest.mark.parametrize(("seen", "cached_uid", "another_claim", "expected"), [
    (False, UID, False, {f"1c:{CARD}"}),
    (True, UID, False, {f"stels:uid:{UID}", f"1c:{CARD}"}),
    (False, "different-tracker", False, {f"stels:uid:{UID}", f"1c:{CARD}"}),
    (False, UID, True, {f"stels:uid:{UID}", f"1c:{CARD}", f"stels:{OTHER}"}),
])
async def test_paused_identity_coverage_follows_current_roster(sessions, seen, cached_uid, another_claim, expected):
    await _seed(sessions)
    await _register(sessions, status="binding_review", seen=seen, verified=False)
    async with sessions.begin() as s:
        roster = await s.get(StelsRosterRun, 1)
        roster.unregistered_uids = [UID]
        s.add(StelsIdentityCache(
            plate=PLATE, uid=cached_uid, vehicle_code=CARD, vin="XTA219010N1234567",
            source="stels_full_vin", fingerprint="fixture", first_confirmed_at=NOW - timedelta(days=1),
            last_confirmed_at=NOW - timedelta(days=1), check_due_at=NOW + timedelta(days=6),
            paused_at=NOW, pause_reason="Изменились сведения о трекере",
        ))
        if another_claim:
            s.add(MileageVehicle(plate=OTHER, uid=UID, since=DAY, checked_at=NOW, status="binding_review"))
    readings = await collect_stels(sessions, NOW)
    assert len(readings) == len(expected)
    assert {reading.vehicle_key for reading in readings} == expected


@pytest.mark.parametrize(("objects", "verified"), [
    ([StelsObject(UID, PLATE, "Kia A123 BC 00")], {PLATE}),
    ([StelsObject(UID, PLATE, "Kia", "Е523ХХ00")], set()),
    ([StelsObject(UID, PLATE, PLATE, OTHER)], set()),
    ([StelsObject(UID, PLATE, "Kia")], set()),
    ([StelsObject(UID, PLATE, PLATE), StelsObject("b", "", PLATE)], set()),
    ([StelsObject(UID, PLATE, PLATE), StelsObject("b", PLATE, OTHER)], set()),
    ([StelsObject(UID, PLATE, PLATE), StelsObject(UID, f"{OTHER} VIN XTA219010N1234567", PLATE)], set()),
    ([StelsObject(UID, PLATE, PLATE), StelsObject("b", "A123 BC 00 VIN XTA219010N1234567", OTHER)], set()),
    ([StelsObject(UID, PLATE, PLATE), StelsObject(UID, "A123 BC 00 VIN XTA219010N1234567", "Kia")], {PLATE}),
    ([StelsObject(UID, PLATE, PLATE), StelsObject("b", f"{OTHER} VIN XTA219010N1234567", OTHER)], {PLATE}),
    ([StelsObject(UID, PLATE, "Kia"), StelsObject(UID, "A123 BC 00 VIN XTA219010N1234567", "Kia")], set()),
])
def test_tracker_plate_and_names_must_independently_agree(objects, verified):
    assert verified_object_bindings(objects, match_objects(objects)) == verified


class _StelsStub:
    def __init__(self):
        self.label = PLATE
        self.extra = []
        self.daily_km = 150

    async def list_objects(self):
        return [StelsObject(UID, PLATE, self.label), *self.extra]

    async def track(self, uid, day, *, now):
        return _track(day, self.daily_km, "complete")


async def test_new_stels_only_vehicle_and_uid_without_plate_enter_the_review(sessions, monkeypatch):
    await _seed(sessions)
    client = _StelsStub()
    client.extra = [StelsObject("new-plate", OTHER, OTHER), StelsObject("without-plate", "??", "Mazda")]
    monkeypatch.setattr(mileage_daily, "fetch_day", _StelsStub.track)
    stats = await mileage_daily.run_daily(sessions, client, now=NOW)
    rows = {r.vehicle_key: r for r in await collect_stels(sessions, NOW)}
    assert stats["vehicles"] == 1 and stats["binding_review"] == 2
    assert len(rows) == 3
    assert "карточки" in rows[f"stels:{OTHER}"].issue
    assert "госномера" in rows["stels:uid:without-plate"].issue
    async with sessions() as s:
        row = await s.get(MileageVehicle, OTHER)
        assert row.status == "binding_review" and row.uid is None


@pytest.mark.parametrize(("revision", "base_km"), [
    ("0018_order_vehicle_match", 20_000),
    ("0018_order_vehicle_match", 20_150),
    ("0021_stels_binding_evidence", 20_000),
    ("0023_stels_track_history", 20_000),
])
async def test_legacy_tracker_schemas_require_a_current_catalogue(tmp_path, monkeypatch, revision, base_km):
    target = tmp_path / "actual-schema.db"
    url = f"sqlite+aiosqlite:///{target}"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(settings=Settings(_env_file=None, database_url=url), configure_logger=False)
    await asyncio.to_thread(command.upgrade, config, "0018_order_vehicle_match")
    engine = create_async_engine(url)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        client = _StelsStub()
        # Pre-0032 databases lack the active directory. They may not fall back
        # to their unfiltered index. Exercise the old GPS schemas independently.
        with pytest.raises(ValueError, match="справочнике"):
            await mileage_daily.run_daily(sessions, client, now=NOW)
        async with engine.begin() as conn:
            await conn.run_sync(CurrentFleetVehicleRow.__table__.create)
            await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": NOW.isoformat()})
        await _seed(sessions, km=base_km)
        monkeypatch.setattr(mileage_daily, "fetch_day", _StelsStub.track)
        stats = await mileage_daily.run_daily(sessions, client, now=NOW)
        assert stats["vehicles"] == 1 and stats["stored"] > 0 and not stats["errors"]
        async with sessions() as s:
            assert not await has_stels_binding_evidence(s)
            row = await s.get(MileageVehicle, PLATE)
            assert (row.through, row.reading_km, row.gps_km) == (DAY, base_km, None)
        digest = evaluate(await collect_stels(sessions, NOW), {})
        assert not digest.alerts and digest.coverage["stels"] == (1, 1)
        if not revision.startswith("0018"):
            await asyncio.to_thread(command.upgrade, config, revision)
            first_verified = NOW + timedelta(hours=1)
            await mileage_daily.run_daily(sessions, client, now=first_verified)
            async with sessions() as s:
                assert await has_stels_binding_evidence(s)
                row = await s.get(MileageVehicle, PLATE)
                assert row.gps_km is None
            [reading] = await collect_stels(sessions, first_verified)
            assert ("ещё нет" if revision.startswith("0023") else "трекером") in reading.issue
            # Only the kilometres after 13:00 Moscow are available for this day.
            client.daily_km = 360

            async def hourly(client, uid, day, *, now):
                sample = await client.track(uid, day, now=now)
                start, _ = day_bounds(day)
                legs = tuple((int((start + timedelta(hours=h)).timestamp() * 1000),
                              int((start + timedelta(hours=h + 1)).timestamp() * 1000), 15.)
                             for h in range(24))
                return DayTrack(sample.day, legs, 25, sample.first_at, sample.last_at, "complete")

            monkeypatch.setattr(mileage_daily, "fetch_day", hourly)
            next_day = first_verified + timedelta(days=1)
            await mileage_daily.run_daily(sessions, client, now=next_day)
            digest = evaluate(await collect_stels(sessions, next_day), {})
            if revision.startswith("0023"):
                assert [a.action for a in digest.alerts] == ["verify"]
                assert digest.alerts[0].current_km == 20_165
            else:
                assert not digest.alerts
            client.label = OTHER
            later = next_day + timedelta(hours=1)
            await mileage_daily.run_daily(sessions, client, now=later)
            [reading] = await collect_stels(sessions, later)
            assert "трекером" in reading.issue
            client.label = PLATE
            recovered = later + timedelta(hours=1)
            await mileage_daily.run_daily(sessions, client, now=recovered)
            [reading] = await collect_stels(sessions, recovered)
            assert ("ещё нет" if revision.startswith("0023") else "трекером") in reading.issue
    finally:
        await engine.dispose()


@pytest.mark.parametrize("confirmed", [True, False])
async def test_auxiliary_card_needs_matching_vin_not_alpha_code(sessions, confirmed):
    vin = "XW8ZZZ61ZGG123456"
    car = FleetVehicle(code=CARD, registration=PLATE, model="Car", registration_certificate="1111111111", vin=vin)
    await HistoryStore(sessions).replace_current_fleet((car,), started_at=NOW, base="Beta")
    async with sessions.begin() as s:
        s.add(VehicleHistoryRow(plate=PLATE, checked_at=NOW))
        s.add(_order("001", "01.11.2026", 10_000, work="ТО ДВС", card=CARD, vin=vin if confirmed else None))
        s.add(_order("020", "19.11.2026", 21_500, card="other-rc-code", vin=vin))
    await _register(sessions, code=f"Beta:{CARD}")
    [reading] = await collect_stels(sessions, NOW)
    if confirmed:
        assert reading.vehicle_key == f"1c:Beta:{CARD}" and not reading.issue and reading.service_km == 10_000
    else:
        assert reading.issue and not evaluate([reading], {}).alerts
