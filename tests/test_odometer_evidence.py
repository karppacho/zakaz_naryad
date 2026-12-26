import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from zakaz.odometer_evidence import EvidenceInput, list_odometer_evidence, record_odometer_evidence

VIN = "XTA219010B0001234"
OTHER = "XWEHN512BK0001234"
PLATE = "А123ВС000"
REPORT = datetime(2026, 12, 2, 7, tzinfo=UTC)
ORDER_DATE = "30.11.2026 10:00:00"
NOW = REPORT + timedelta(hours=5)


@pytest.fixture()
def evidence_databases(tmp_path):
    fleet = tmp_path / "fleet.sqlite3"
    reports = tmp_path / "reports.sqlite3"
    with closing(sqlite3.connect(fleet)) as db, db:
        db.execute("CREATE TABLE fleet_vehicles (code TEXT, plate TEXT)")
        db.execute("INSERT INTO fleet_vehicles VALUES (?, ?)", ("retired", PLATE))
        db.execute("CREATE TABLE current_fleet_vehicles (code TEXT, plate TEXT)")
        db.execute("INSERT INTO current_fleet_vehicles VALUES (?, ?)", ("001", PLATE))
        db.execute("CREATE TABLE service_meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO service_meta VALUES ('fleet.current_catalogue_at', 'snapshot')")
        db.execute(
            "CREATE TABLE fleet_orders (plate TEXT, number TEXT, order_date TEXT, summary TEXT, snapshot TEXT, "
            "vin TEXT, vin_conflict INTEGER, vehicle_code TEXT)"
        )
        db.execute(
            "INSERT INTO fleet_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (PLATE, "26113080001", ORDER_DATE,
             json.dumps({"number": "26113080001", "date": ORDER_DATE, "plate": PLATE, "mileage": 30_000}),
             None, VIN, 0, None),
        )
    with closing(sqlite3.connect(reports)) as db, db:
        db.execute("CREATE TABLE drivematics_reports (id INTEGER, exported_at TEXT, content_sha256 TEXT)")
        db.execute("CREATE TABLE drivematics_readings (report_id INTEGER, vin TEXT, number TEXT, mileage_km INTEGER)")
        db.execute(
            "INSERT INTO drivematics_reports VALUES (?, ?, ?)",
            (1, REPORT.replace(tzinfo=None).isoformat(" "), "1" * 64),
        )
        db.execute("INSERT INTO drivematics_readings VALUES (?, ?, ?, ?)", (1, VIN, PLATE, 22_000))
        db.execute("INSERT INTO drivematics_readings VALUES (?, ?, ?, ?)", (1, OTHER, "А432КЕ002", 22_010))
    return fleet, reports


def _evidence(**changes):
    values = dict(
        plate=PLATE, vin=VIN, measured_at=REPORT + timedelta(hours=1), mileage_km=22_010,
        source="dashboard", reference="Фото одометра №12", exported_at=REPORT,
        order_number="26113080001", order_date=ORDER_DATE,
    )
    return EvidenceInput(**(values | changes))


def test_records_and_reuses_evidence_without_changing_originals(evidence_databases):
    fleet, reports = evidence_databases
    assert list_odometer_evidence(reports) == []
    first = record_odometer_evidence(fleet, reports, _evidence(), now=NOW)
    again = record_odometer_evidence(fleet, reports, _evidence(), now=NOW + timedelta(hours=1))
    assert again == first
    assert first.odometer_km == 22_010
    assert first.original_xlsx_km == 22_000
    assert first.original_order_km == 30_000
    assert first.export_sha256 == "1" * 64
    assert list_odometer_evidence(reports, vin=VIN) == [first]
    assert list_odometer_evidence(reports, vin=OTHER) == []
    with pytest.raises(ValueError):
        record_odometer_evidence(fleet, reports, _evidence(mileage_km=22_099), now=NOW)
    with closing(sqlite3.connect(reports)) as db:
        assert db.execute("SELECT mileage_km FROM drivematics_readings WHERE vin=?", (VIN,)).fetchone() == (22_000,)
    with closing(sqlite3.connect(fleet)) as db:
        summary, = db.execute("SELECT summary FROM fleet_orders").fetchone()
        assert json.loads(summary)["mileage"] == 30_000


@pytest.mark.parametrize("changes", [
    {"vin": OTHER},
    {"measured_at": REPORT.replace(tzinfo=None)},
    {"measured_at": REPORT - timedelta(seconds=1)},
    {"measured_at": NOW + timedelta(seconds=1)},
    {"exported_at": REPORT + timedelta(minutes=5)},
    {"order_date": "01.12.2026 10:00:00"},
    {"mileage_km": 0},
    {"reference": " "},
])
def test_rejects_mismatched_identity_dates_and_invalid_values(evidence_databases, changes):
    fleet, reports = evidence_databases
    with pytest.raises(ValueError):
        record_odometer_evidence(fleet, reports, _evidence(**changes), now=NOW)
    assert list_odometer_evidence(reports) == []


def test_document_evidence_is_tied_to_its_original_order_date(evidence_databases):
    fleet, reports = evidence_databases
    original = datetime(2026, 11, 30, 7, tzinfo=UTC)
    row = record_odometer_evidence(
        fleet, reports, _evidence(source="document", measured_at=original, reference="Акт исправления 71"), now=NOW,
    )
    assert row.measured_at == original
    assert row.original_order_km == 30_000
    assert list_odometer_evidence(reports, before=NOW - timedelta(seconds=1)) == []

def test_saved_originals_do_not_change_after_source_correction(evidence_databases):
    fleet, reports = evidence_databases
    first = record_odometer_evidence(fleet, reports, _evidence(), now=NOW)
    with closing(sqlite3.connect(fleet)) as db, db:
        raw, = db.execute("SELECT summary FROM fleet_orders").fetchone()
        summary = json.loads(raw)
        summary["mileage"] = 22_000
        db.execute("UPDATE fleet_orders SET summary=?", (json.dumps(summary),))
    with closing(sqlite3.connect(reports)) as db, db:
        db.execute("UPDATE drivematics_readings SET mileage_km=? WHERE vin=?", (22_100, VIN))

    assert list_odometer_evidence(reports, plate=PLATE)[0].original_order_km == 30_000
    assert list_odometer_evidence(reports, plate=PLATE)[0].original_xlsx_km == 22_000
    assert record_odometer_evidence(fleet, reports, _evidence(), now=NOW) == first


def test_rejects_conflict_with_verified_original_order_vin(evidence_databases):
    fleet, reports = evidence_databases
    from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument

    document = OneCSnapshot(
        document=SnapshotDocument(number="26113080001", date=ORDER_DATE), vehicle_display=PLATE,
        plate=PLATE, mileage=30_000, vin=OTHER, source_identity_verified=True,
    )
    with closing(sqlite3.connect(fleet)) as db, db:
        db.execute("UPDATE fleet_orders SET snapshot=?", (document.model_dump_json(),))
    with pytest.raises(ValueError, match="VIN"):
        record_odometer_evidence(fleet, reports, _evidence(), now=NOW)


@pytest.mark.parametrize("retired", [False, True])
def test_archive_cannot_rescue_inconsistent_or_missing_current_identity(evidence_databases, retired):
    fleet, reports = evidence_databases
    with closing(sqlite3.connect(fleet)) as db, db:
        db.execute("UPDATE fleet_vehicles SET code = '001'")
        if retired:
            db.execute("DELETE FROM current_fleet_vehicles")
        else:
            db.execute("INSERT INTO service_meta VALUES ('fleet.current_catalogue_at.vins', ?)",
                       (json.dumps({"captured_at": "snapshot", "vins": {"001": OTHER}}),))
    with pytest.raises(ValueError):
        record_odometer_evidence(fleet, reports, _evidence(), now=NOW)
    assert list_odometer_evidence(reports) == []
