from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from zakaz import drivematics_xlsx
from zakaz.drivematics_xlsx import DrivematicsRow, read_report, read_report_bytes

VIN1 = "JH4KA8260MC000001"
VIN2 = "JH4KA8260MC000002"


def _report(*rows, extra_sheet=None):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    if extra_sheet:
        sheet = workbook.create_sheet()
        for row in extra_sheet:
            sheet.append(row)
    with BytesIO() as output:
        workbook.save(output)
        return output.getvalue()


def test_reads_columns_by_header_and_preserves_original_optional_text():
    content = _report(
        ["Номер", "SH", " Пробег ", "Модель", "vin"],
        [" А000АА00 ", "=1+2", 123456, "Модель  А ", f" {VIN1.lower()} "],
        [None, None, None, None, None],
        ["В000ВВ00", None, 0, None, VIN2],
    )

    assert read_report(content) == (
        DrivematicsRow(VIN1, 123456, " А000АА00 ", "Модель  А "),
        DrivematicsRow(VIN2, 0, "В000ВВ00", ""),
    )


@pytest.mark.parametrize("mileage", [12.0, " 12 "])
def test_accepts_whole_kilometer_readings_with_only_required_headers(mileage):
    content = _report(["VIN", "Пробег"], [VIN1, mileage])

    assert read_report(content) == (DrivematicsRow(VIN1, 12, "", ""),)


def test_rejects_the_older_layout_without_vin():
    content = _report(["Модель", "Номер", "SH", "Пробег"], ["Модель", "Номер", VIN1, 234])

    with pytest.raises(ValueError, match="заголовок «VIN»"):
        read_report(content)


@pytest.mark.parametrize("content", [b"", b"not an xlsx"])
def test_rejects_empty_or_invalid_xlsx(content):
    with pytest.raises(ValueError, match="XLSX"):
        read_report(content)


def test_reads_file_at_exact_size_limit(monkeypatch, tmp_path):
    content = _report(["VIN", "Пробег"], [VIN1, 123])
    path = tmp_path / "report.xlsx"
    path.write_bytes(content)
    monkeypatch.setattr(drivematics_xlsx, "_MAX_FILE_BYTES", len(content))

    assert read_report_bytes(path) == content


def test_oversized_file_read_stops_one_byte_after_limit(monkeypatch):
    monkeypatch.setattr(drivematics_xlsx, "_MAX_FILE_BYTES", 4)
    path = MagicMock(spec=Path)
    source = path.open.return_value.__enter__.return_value
    source.read.side_effect = BytesIO(b"123456789").read

    with pytest.raises(ValueError, match="Файл XLSX слишком большой"):
        read_report_bytes(path)

    source.read.assert_called_once_with(5)


@pytest.mark.parametrize("headers", [["VIN", "Пробег"], ["VIN", "Пробег", "vin"]])
def test_rejects_header_only_or_ambiguous_reports(headers):
    with pytest.raises(ValueError, match="строк с машинами|повторяется заголовок"):
        read_report(_report(headers))


@pytest.mark.parametrize("mileage", [None, -10, 1.5, True, "=1+2", "1 000 км", 2**64])
def test_rejects_missing_or_invalid_mileage_without_exposing_vin(mileage):
    content = _report(["VIN", "Пробег"], [VIN1, mileage])

    with pytest.raises(ValueError, match="Пробег") as error:
        read_report(content)

    assert VIN1 not in str(error.value)


@pytest.mark.parametrize("vin", [None, "00000000000000000", "не VIN", '="JH4KA8260MC000001"'])
def test_rejects_missing_or_invalid_vin(vin):
    with pytest.raises(ValueError, match="VIN"):
        read_report(_report(["VIN", "Пробег"], [vin, 123]))


@pytest.mark.parametrize("second_mileage", [123, 456])
def test_rejects_both_exact_and_conflicting_duplicate_vins(second_mileage):
    content = _report(["VIN", "Пробег"], [VIN1, 123], [VIN1.lower(), second_mileage])

    with pytest.raises(ValueError, match="повторяется VIN") as error:
        read_report(content)

    assert VIN1 not in str(error.value)


def test_rejects_formula_in_an_optional_field():
    content = _report(["VIN", "Пробег", "Модель"], [VIN1, 123, '=CONCAT("A","B")'])

    with pytest.raises(ValueError, match="Модель"):
        read_report(content)


def test_rejects_multiple_worksheets():
    rows = (["VIN", "Пробег"], [VIN1, 123])

    with pytest.raises(ValueError, match="один лист"):
        read_report(_report(*rows, extra_sheet=rows))


def test_rejects_missing_mileage_header():
    with pytest.raises(ValueError, match="заголовок «Пробег»"):
        read_report(_report(["VIN", "Номер"], [VIN1, "А000АА00"]))


def test_reads_rows_even_when_declared_sheet_dimensions_are_too_small():
    content = _report(["VIN", "Пробег"], [VIN1, 123], [VIN2, 456])
    with ZipFile(BytesIO(content)) as original, BytesIO() as changed:
        with ZipFile(changed, "w") as archive:
            for name in original.namelist():
                data = original.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    data = data.replace(b'<dimension ref="A1:B3"', b'<dimension ref="A1:B2"')
                archive.writestr(name, data)
        assert len(read_report(changed.getvalue())) == 2
