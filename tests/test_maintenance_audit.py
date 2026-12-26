import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
import test_engine_due_drivematics as drive

from zakaz import maintenance_audit as audit
from zakaz.drivematics_roster import ExportCoverage, approve_roster, record_export_receipt
from zakaz.engine_due import EngineAlert
from zakaz.maintenance_source import MileageReading, ReadingHistory
from zakaz.mileage_fleet import StelsRosterRun
from zakaz.storage import ServiceMeta

fleet_databases = drive.databases
NOW = datetime(2026, 12, 23, 8, 15, tzinfo=UTC)
ORDER_DATE = datetime(2026, 12, 19, 21, tzinfo=UTC)
GPS_FROM = ORDER_DATE + timedelta(days=1)
END = datetime(2026, 12, 22, 21, tzinfo=UTC)
SERVICE = MileageReading("event-a", NOW - timedelta(days=60), NOW - timedelta(days=60),
                         10_000, False, ("engine", "gearbox"), True)
LAST = MileageReading("event-b", ORDER_DATE, GPS_FROM, 20_150, True, (), True)
HISTORY = ReadingHistory((SERVICE, LAST), ())
ALERT = EngineAlert("stels", "1c:1", "А001АА00", "event-a", 10_000, 20_150, 150,
                    "invite", one_c_date="2026-12-20")


@pytest.mark.parametrize("changes", [
    {"service_id": "older"}, {"service_km": 10_001}, {"current_km": 20_151},
    {"one_c_date": "2026-12-21"}, {"overrun_km": 149}, {"interval_km": 9_999},
])
def test_wrong_cycle_date_threshold_or_odometer_is_never_confirmed(changes):
    assert audit._reason(replace(ALERT, **changes), HISTORY, {}, None, None, END) != "register"


def test_independent_1c_when_export_has_no_measurement_clock():
    alert = replace(ALERT, source="drivematics", unit="gearbox", interval_km=10_149, overrun_km=1)
    sample = SimpleNamespace(mileage_km=50_000, measured_at=None)
    assert audit._reason(alert, HISTORY, {(ALERT.plate, "1"): 10_149}, None, sample, END) == "register"
    assert audit._reason(alert, HISTORY, {}, None, sample, END) == "interval"
    assert audit._reason(alert, HISTORY, {(ALERT.plate, "1"): 10_150}, None, sample, END) == "interval"
    from_file = replace(ALERT, source="drivematics", current_km=50_000, overrun_km=30_000, one_c_date=None)
    assert audit._reason(from_file, HISTORY, {}, None, sample, END) == "measurement"
    sample.measured_at = NOW - timedelta(hours=2)
    assert audit._reason(from_file, HISTORY, {}, None, sample, END) == "panel"


@pytest.mark.parametrize("change,expected", [
    ({}, "gps"), ({"next": "check_archive", "gaps": ((GPS_FROM, END),), "estimate_km": None}, "gps_partial"),
    ({"gps_from": ORDER_DATE}, "path"), ({"document_at": GPS_FROM}, "path"), ({"through": NOW}, "path"),
    ({"next": "confirm_installation"}, "path"), ({"gps_km": None}, "path"),
])
def test_day_only_document_is_not_the_start_of_gps_and_partial_path_is_not_a_total(change, expected):
    history = replace(HISTORY, readings=(SERVICE, replace(LAST, mileage=20_000)))
    row = dict(document_at=ORDER_DATE, day_only=True, gps_from=GPS_FROM, through=END,
               odometer_km=20_000, gps_km=150.8, gaps=(), estimate_km=20_150, next="estimate_only")
    row.update(change)
    alert = replace(ALERT, action="verify", one_c_date=None)
    assert audit._reason(alert, history, {}, row, None, END) == expected


@pytest.mark.parametrize("history", [
    None, replace(HISTORY, review=("conflict",)),
    replace(HISTORY, readings=(SERVICE, replace(LAST, vehicle_verified=False))),
    replace(HISTORY, uncertain_services=("engine",)),
])
def test_missing_or_unproven_record_is_not_an_invitation(history):
    assert audit._reason(ALERT, history, {}, None, None, END) == "cycle"


def databases(tmp_path):
    reports = tmp_path / "reports.db"
    order = tmp_path / "orders.db"
    schedule = tmp_path / "drivematics-reports" / "schedule.sqlite3"
    schedule.parent.mkdir()
    for path in (order, reports, schedule):
        with closing(sqlite3.connect(path)) as db:
            db.execute("create table marker(value integer)")
    return order, reports, schedule


def test_snapshot_guard_detects_changes_without_writing(tmp_path):
    paths = databases(tmp_path)
    with pytest.raises(ValueError, match="изменил"):
        with audit._stable_files(paths):
            with closing(sqlite3.connect(paths[1])) as db, db:
                db.execute("insert into marker values(1)")


async def test_missing_receipts_are_not_created(tmp_path):
    orders, reports, schedule = databases(tmp_path)
    with pytest.raises(ValueError):
        await audit.load_maintenance_audit(orders, reports, now=NOW)
    schedule.unlink()
    with pytest.raises(ValueError):
        await audit.load_maintenance_audit(orders, reports, now=NOW)
    assert not schedule.exists()


@pytest.mark.parametrize("case", ["complete", "late", "missing_vin", "partial", "stale"])
async def test_morning_snapshot_needs_receipt_roster_and_full_register(tmp_path, fleet_databases, case):
    main, reports = fleet_databases
    order, report = tmp_path / "onec.db", tmp_path / "reports.db"
    now = drive.NOW
    stamp = now.replace(hour=7)
    await drive._write(main, drive._maintained(), drive._row("102", "30.11.2026 12:00:00", 20_150))
    async with main.begin() as s:
        s.add(StelsRosterRun(id=1, checked_at=now, unregistered_uids=["unmapped"]))
        if case == "partial":
            s.add(ServiceMeta(key="fleet.order_register_incomplete", value=now.isoformat()))
        if case == "stale":
            (await s.get(ServiceMeta, "fleet.order_register_at")).value = (now - timedelta(hours=27)).isoformat()
    vins = [drive.VIN, drive.OTHER_VIN] if case == "missing_vin" else [drive.VIN]
    approve_roster(report, vins, now.date(), 0, "test", confirmed_at=stamp)
    rows = (replace(drive.FIRST, mileage_km=20_200),)
    await drive._report(reports, *rows, at=stamp)
    accepted = stamp + timedelta(minutes=31 if case == "late" else 1)
    record_export_receipt(report, stamp, sha256(repr(rows).encode()).hexdigest(), accepted)
    if case != "complete":
        with pytest.raises(ValueError):
            await audit.load_maintenance_audit(order, report, now=now)
        return
    result = await audit.load_maintenance_audit(order, report, now=now)
    assert result.coverage.exported_at == stamp and result.missing_times == 1
    assert result.invite_cars == 1 and result.reasons == {"register": 1}
    assert result.register_sources == {"drivematics": 1}
    assert "справочник пуст" in audit.format_maintenance_audit(result)


def test_aggregate_does_not_expose_identifiers_and_counts_both_units_once():
    coverage = ExportCoverage(NOW - timedelta(hours=1), 2, 2, 2, 0)
    other = replace(ALERT, unit="gearbox", interval_km=10_000)
    result = audit._summarize(
        [(ALERT, "register"), (other, "register"), (replace(ALERT, plate="В002ВВ00", vehicle_key="1c:2",
                                                         action="verify"), "gps_partial")],
        checked_at=NOW, register_at=NOW - timedelta(hours=12), coverage=coverage,
        missing_times=2, standards=2, missing_intervals=("Test Automatic",),
    )
    assert result.invite_cars == 1 and result.verify_cars == 1
    text = audit.format_maintenance_audit(result)
    assert ALERT.plate not in text and "event-a" not in text and "1c:1" not in text
    assert "Test Automatic" in text and "2 из 2" in text
    assert "23.12.2026 00:00 МСК" in text and "СТЕЛС: 2" in text
