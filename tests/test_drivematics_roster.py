from datetime import UTC, date, datetime, timedelta

import pytest

from zakaz.drivematics_roster import (
    approve_roster,
    choose_export,
    expected_roster,
    record_export_receipt,
    report_receipts,
)

FIRST = "XTA219010B0001234"
SECOND = "XWEHN512BK0001234"
THIRD = "JH4KA8260MC000001"
DAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 7, tzinfo=UTC)


def test_same_number_of_rows_does_not_make_an_export_full():
    known = frozenset((FIRST, SECOND))
    candidates = {1: {FIRST}, 2: {FIRST, THIRD}, 3: {SECOND, THIRD}, 4: {FIRST, SECOND}}
    assert choose_export(known, candidates) == 4
    assert choose_export(known, dict(list(candidates.items())[:-1])) == 3
    assert choose_export(None, candidates) == 4


def test_roster_versions_have_an_effective_date_and_authorisation_time(tmp_path):
    database = tmp_path / "pilot.sqlite3"
    database.touch()
    assert expected_roster(database, DAY) is None
    original = approve_roster(database, [FIRST, SECOND], DAY, 0, "source", confirmed_at=NOW)
    later_confirmed = NOW + timedelta(hours=5)
    amended = approve_roster(
        database, [SECOND, THIRD], DAY, original.version, "later", confirmed_at=later_confirmed
    )
    assert amended.version == 2
    assert expected_roster(database, DAY, confirmed_before=NOW).vins == {FIRST, SECOND}
    assert expected_roster(database, DAY, confirmed_before=later_confirmed).vins == {SECOND, THIRD}
    assert expected_roster(database, DAY - timedelta(days=1)) is None
    with pytest.raises(ValueError):
        approve_roster(database, [FIRST], DAY, original.version, "other")
    with pytest.raises(ValueError):
        approve_roster(database, [THIRD, THIRD], DAY, amended.version, "duplicated")


def test_report_receipts_are_idempotent_and_keep_acceptance_date(tmp_path):
    database = tmp_path / "pilot.sqlite3"
    assert report_receipts(database, NOW) is None
    record_export_receipt(database, NOW, "a" * 64, NOW + timedelta(minutes=5))
    record_export_receipt(database, NOW, "a" * 64, NOW + timedelta(minutes=25))
    record_export_receipt(database, NOW, "b" * 64, NOW + timedelta(minutes=25))
    assert report_receipts(database, NOW + timedelta(minutes=10)) == {(NOW, "a" * 64)}
    assert report_receipts(database, NOW) == set()

def test_operator_approves_only_explicitly_and_can_compare_an_xlsx(tmp_path):
    import json
    from hashlib import sha256
    from sqlite3 import connect

    import typer
    from openpyxl import Workbook
    from typer.testing import CliRunner

    from zakaz.drivematics_roster import drivematics_roster_approve, drivematics_roster_show

    database = tmp_path / "pilot.sqlite3"
    with connect(database) as db:
        db.execute("CREATE TABLE drivematics_reports (id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE drivematics_readings (id INTEGER PRIMARY KEY)")
    roster = tmp_path / "approved.txt"
    roster.write_text(f"{FIRST}\n{SECOND}\n", encoding="utf-8")
    report = tmp_path / "cars.xlsx"
    workbook = Workbook()
    workbook.active.append(["VIN", "Пробег"])
    workbook.active.append([FIRST, 100])
    workbook.active.append([THIRD, 200])
    workbook.save(report)
    app = typer.Typer()
    app.command("approve")(drivematics_roster_approve)
    app.command("show")(drivematics_roster_show)
    runner = CliRunner()
    query = ["show", "--database", str(database), "--date", DAY.isoformat(), "--report", str(report)]
    first_check = runner.invoke(app, query)
    assert first_check.exit_code == 0
    assert json.loads(first_check.output)["status"] == "unknown"

    response = runner.invoke(app, [
        "approve", str(roster), "--database", str(database), "--effective-from", DAY.isoformat(),
        "--base-version", "0", "--evidence", "Confirmed source",
    ])
    assert response.exit_code == 0
    assert json.loads(response.output)["evidence"].endswith(f"[SHA-256 {sha256(roster.read_bytes()).hexdigest()}]")

    comparison = runner.invoke(app, query)
    assert comparison.exit_code == 0
    assert json.loads(comparison.output)["report"] == {
        "sha256": sha256(report.read_bytes()).hexdigest(), "received": 2,
        "missing": [SECOND], "outside_roster": [THIRD],
    }

    replacement = runner.invoke(app, [
        "approve", str(report), "--database", str(database), "--effective-from", DAY.isoformat(),
        "--base-version", "1", "--evidence", "Approved replacement",
    ])
    assert replacement.exit_code == 0
    assert json.loads(replacement.output)["version"] == 2
    assert set(json.loads(replacement.output)["vins"]) == {FIRST, THIRD}
