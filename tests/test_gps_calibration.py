from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import test_maintenance_source as fixtures

from zakaz.gps_calibration import format_gps_calibration, load_gps_calibration
from zakaz.mileage_check import readonly_sessions
from zakaz.mileage_daily import AUTO_IDENTITY_BASIS
from zakaz.mileage_day import DayTrack
from zakaz.mileage_fleet import StelsBindingPeriod
from zakaz.mileage_ledger import MileageLedger
from zakaz.storage import CurrentFleetVehicleRow

sessions = fixtures.sessions
PLATE = fixtures.PLATE
DAY = date(2026, 11, 26)
START = datetime(2026, 11, 26, 9, tzinfo=UTC)
END = START + timedelta(hours=1)
UID = "diagnostic-test-uid"


def period(plate=PLATE, *, start=START, end=END, code="100 22", uid=UID):
    return StelsBindingPeriod(plate=plate, valid_from=start, valid_to=end,
                              vehicle_code=code, uid=uid, basis="Подтверждённая привязка")


async def seed(sessions, *, mode=None):
    first = "25.11.2026" if mode == "day_only" else "26.11.2026 12:00:00"
    end_km = 50_000 if mode == "zero" else 50_100
    if mode == "jump":
        end_km = 50_700
    orders = [fixtures.row("private-order-one", first, 50_000),
              fixtures.row("private-order-two", "26.11.2026 13:00:00", end_km)]
    if mode == "history_review":
        orders.append(fixtures.row("private-order-conflict", "26.11.2026 12:30:00", 49_000))
    for order in orders:
        order.vehicle_code = "10022"
    records = [CurrentFleetVehicleRow(code="10022", registration=PLATE, model="Test", plate=PLATE),
               period(code="9999" if mode == "other_card" else "100 22"), *orders]
    if mode == "same_plate_overlap":
        records.append(period(start=START + timedelta(minutes=10), uid="other-test-uid"))
    if mode == "same_uid_overlap":
        records.append(period(fixtures.SECOND, start=START + timedelta(minutes=10)))
    if mode == "same_code_overlap":
        records.append(period(fixtures.SECOND, start=START + timedelta(minutes=10), uid="other", code="10022"))
    if mode == "unproved":
        records[1].basis = AUTO_IDENTITY_BASIS
    async with sessions.begin() as session:
        session.add_all(records)
    track_end = END - timedelta(minutes=5) if mode == "partial" else END
    track = DayTrack(DAY, ((int(START.timestamp() * 1000), int(track_end.timestamp() * 1000), 105),),
                     2, START, track_end, "partial")
    await MileageLedger(sessions).save_day(PLATE, UID, track, checked_at=fixtures.NOW, binding_since=START)


async def read_report(sessions):
    url = sessions.kw["bind"].url
    async with readonly_sessions(Path(url.database), str(url)) as reader:
        return await load_gps_calibration(reader, now=fixtures.NOW)


async def test_exact_pair_normalizes_code_and_accepts_full_coverage_within_partial_day(sessions):
    await seed(sessions)
    result = await read_report(sessions)
    pair, = result.pairs
    assert (pair.start, pair.end, pair.odometer_km, pair.gps_km) == (START, END, 100, 105)
    assert not pair.reasons
    assert pair.covered_seconds == 3600
    assert (pair.difference_km, pair.difference_pct) == (5, 5)
    text = format_gps_calibration(result)
    assert "пригодны для оценки: 1" in text
    assert "+5.00 км (+5.00%)" in text
    assert "Одного наблюдения недостаточно для допуска" in text
    assert "Рабочий допуск по этим данным не установлен" in text
    assert "private-order-" not in text
    assert UID not in text


@pytest.mark.parametrize(("mode", "reason", "covered"), [
    ("partial", "неполное или спорное покрытие GPS", 3300),
    ("zero", "одометр 1С не вырос", 3600),
    ("history_review", "есть неразрешённые замечания к истории 1С", 3600),
    ("other_card", "нет подтверждённой привязки этой карточки на весь интервал", None),
    ("same_plate_overlap", "смена или пересечение периодов привязки", None),
    ("same_uid_overlap", "трекер одновременно привязан к другой машине", None),
    ("same_code_overlap", "у карточки 1С одновременно несколько привязок", None),
    ("jump", "необъяснимый скачок пробега в 1С", 3600),
    ("unproved", "не подтверждена идентификация трекера", 3600),
    ("day_only", "у отметки 1С нет точного времени", None),
])
async def test_diagnostics_do_not_enter_error_statistics(sessions, mode, reason, covered):
    await seed(sessions, mode=mode)
    result = await read_report(sessions)
    pair, = result.pairs
    assert reason in pair.reasons
    assert pair.covered_seconds == covered
    assert pair.difference_km is None
    assert pair.difference_pct is None
    text = format_gps_calibration(result)
    assert "пригодны для оценки: 0" in text
    assert "медиана" not in text
    assert "private-order-" not in text


async def test_no_versioned_tracks_and_no_future_pairs(sessions):
    assert (await read_report(sessions)).window is None
    await seed(sessions)
    result = await load_gps_calibration(sessions, now=START + timedelta(minutes=30))
    assert not result.pairs


@pytest.mark.parametrize("case", [
    "legacy", "changed", "too_late", "confirmed", "now_direct", "now_full", "open_missing", "open_short", "open_ok",
])
async def test_real_cache_cannot_backdate_a_suffix_proof(sessions, case):
    from zakaz.fleet_store import HistoryStore
    from zakaz.mileage_fleet import (
        ROSTER_BASIS,
        SUFFIX_BASIS,
        MileageVehicle,
        StelsBindingEvidence,
        StelsIdentityCache,
    )
    from zakaz.one_c_search import FleetVehicle
    from zakaz.stels_identity_cache import OFFICIAL_PLATE

    await seed(sessions)
    vin = "XTA219010N1234567"
    car = FleetVehicle("10022", PLATE, "Test", "1111111111", vin)
    for base in ("Alpha", "Beta", "Gamma"):
        await HistoryStore(sessions).replace_current_fleet((car,), started_at=fixtures.NOW, base=base)
    async with sessions.begin() as s:
        entry = await s.get(StelsBindingPeriod, (PLATE, START))
        entry.basis = {"legacy": AUTO_IDENTITY_BASIS, "changed": ROSTER_BASIS}.get(case, SUFFIX_BASIS)
        first = START + timedelta(minutes=5) if case == "too_late" else START
        if case.startswith("open_"):
            entry.valid_to = None
            if case != "open_missing":
                verified = END if case == "open_ok" else END - timedelta(seconds=1)
                s.add(MileageVehicle(plate=PLATE, uid=UID, vehicle_code="10022", since=DAY,
                                     status="current", checked_at=verified))
                s.add(StelsBindingEvidence(plate=PLATE, verified_since=START, verified_at=verified, seen_at=verified))
        s.add(StelsIdentityCache(plate=PLATE, uid=UID, vehicle_code="10022", vin=vin,
                                 source="stels_full_vin" if case == "now_full" else "stels_vin_suffix",
                                 paused_at=END if case == "now_direct" else None,
                                 pause_reason=OFFICIAL_PLATE if case == "now_direct" else None, fingerprint="fixture",
                                 first_confirmed_at=first, last_confirmed_at=END,
                                 check_due_at=END + timedelta(days=7)))
    pair, = (await read_report(sessions)).pairs
    accepted = case in {"confirmed", "now_direct", "now_full", "open_ok"}
    assert pair.gps_km == 105 and (not pair.reasons) == accepted
    assert pair.difference_pct == (5 if accepted else None)


@pytest.mark.parametrize("partial", [False, True])
async def test_suffix_review_never_becomes_a_calibration_pair(sessions, monkeypatch, partial):
    import zakaz.gps_calibration as calibration

    await seed(sessions, mode="partial" if partial else None)
    issue = "Уникальность окончания VIN СТЕЛС не подтверждена по всем трём базам 1С."
    monkeypatch.setattr(calibration, "binding_identity_issue", lambda *a, **kw: issue)
    result = await read_report(sessions)
    pair, = result.pairs
    assert issue in pair.reasons and pair.difference_pct is None
    text = format_gps_calibration(result)
    assert "пригодны для оценки: 0" in text
    assert f"Только проверка окончания VIN: {int(not partial)}" in text
    assert "медиана" not in text
