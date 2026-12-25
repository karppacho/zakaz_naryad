import json

import pytest
import typer
from openpyxl import Workbook
from typer.testing import CliRunner

from zakaz.drivematics_compare import compare_reports, drivematics_compare
from zakaz.drivematics_xlsx import DrivematicsRow

VIN = "JH4KA8260MC000001"
OTHER_VIN = "JH4KA8260MC000002"


def _row(vin, mileage_km):
    return DrivematicsRow(vin=vin, mileage_km=mileage_km, number="А000АА00", model="Модель")


def test_compare_reports_counts_by_full_vin():
    unchanged = "JH4KA8260MC000003"
    missing = "JH4KA8260MC000004"
    added = "JH4KA8260MC000005"
    old = [_row(VIN, 100), _row(OTHER_VIN, 200), _row(unchanged, 300), _row(missing, 400)]
    new = [_row(OTHER_VIN, 194), _row(VIN, 110), _row(added, 500), _row(unchanged, 300)]

    assert compare_reports(old, new) == {
        "old_count": 4,
        "new_count": 4,
        "increased_count": 1,
        "decreased_count": 1,
        "unchanged_count": 1,
        "added_count": 1,
        "missing_count": 1,
    }


@pytest.mark.parametrize(
    ("old_km", "new_km", "delta_km", "status"),
    [
        (100, 110, 10, "increased"),
        (110, 100, -10, "decreased"),
        (100, 100, 0, "unchanged"),
        (0, 0, 0, "unchanged"),
        (None, 110, None, "added"),
        (100, None, None, "missing"),
        (None, None, None, "absent"),
    ],
)
def test_compare_one_vin_shows_mileage_and_presence(old_km, new_km, delta_km, status):
    old = [_row(OTHER_VIN, 200)] if old_km is None else [_row(VIN, old_km)]
    new = [_row(OTHER_VIN, 210)] if new_km is None else [_row(VIN, new_km)]

    assert compare_reports(old, new, vin=f" {VIN.lower()} ") == {
        "vin": VIN,
        "old_mileage_km": old_km,
        "new_mileage_km": new_km,
        "delta_km": delta_km,
        "status": status,
    }


def test_compare_cli_reads_two_xlsx_files(tmp_path):
    app = typer.Typer()
    app.command()(drivematics_compare)
    paths = [tmp_path / "old.xlsx", tmp_path / "new.xlsx"]
    for path, km in zip(paths, [120, 132], strict=True):
        workbook = Workbook()
        workbook.active.append(["VIN", "Пробег", "Номер", "Модель"])
        workbook.active.append([VIN, km, "А000АА00", "Модель"])
        workbook.active.append([OTHER_VIN, 500, "А111АА11", "Другая модель"])
        workbook.save(path)

    runner = CliRunner()
    arguments = [str(path) for path in paths]
    summary = runner.invoke(app, arguments)
    selected = runner.invoke(app, [*arguments, "--vin", VIN])
    invalid_vin = runner.invoke(app, [*arguments, "--vin", VIN[-6:]])

    assert summary.exit_code == 0, summary.output
    assert json.loads(summary.stdout)["increased_count"] == 1
    assert VIN not in summary.stdout and OTHER_VIN not in summary.stdout
    assert selected.exit_code == 0, selected.output
    assert json.loads(selected.stdout)["delta_km"] == 12
    assert OTHER_VIN not in selected.stdout and "А000АА00" not in selected.stdout
    assert invalid_vin.exit_code == 2
    assert "VIN" in invalid_vin.output

    paths[1].write_bytes(b"not an xlsx file")
    broken = runner.invoke(app, arguments)
    assert broken.exit_code == 2
    assert "NEW_XLSX" in broken.output
