"""Read absolute odometer readings from a Drivematics «Машины» XLSX."""

from contextlib import closing
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook

from zakaz.domain import source_vin

_COLUMN_NAMES = {name.casefold(): name for name in ("VIN", "Пробег", "Номер", "Модель")}
_MAX_FILE_BYTES = 8 * 1024 * 1024
_FILE_TOO_LARGE = "Файл XLSX слишком большой."
_MAX_EXPANDED_BYTES = 32 * 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 512
_MAX_COLUMNS = 128
_MAX_ROWS = 10_001
_MAX_MILEAGE_KM = 2**63 - 1


@dataclass(frozen=True)
class DrivematicsRow:
    vin: str
    mileage_km: int
    number: str
    model: str


class _InvalidReport(ValueError):
    """A validation error whose message is safe to show to the operator."""


def read_report_bytes(path: Path) -> bytes:
    """Read an XLSX file with the same size limit as the parser."""
    with path.open("rb") as source:
        content = source.read(_MAX_FILE_BYTES + 1)
    if len(content) > _MAX_FILE_BYTES:
        raise _InvalidReport(_FILE_TOO_LARGE)
    return content


def read_report(content: bytes) -> tuple[DrivematicsRow, ...]:
    """Return all rows of one report or raise ValueError for the entire snapshot."""
    if not content:
        raise _InvalidReport("Файл XLSX пуст.")
    if len(content) > _MAX_FILE_BYTES:
        raise _InvalidReport(_FILE_TOO_LARGE)

    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            if (
                len(members) > _MAX_ARCHIVE_MEMBERS
                or sum(member.file_size for member in members) > _MAX_EXPANDED_BYTES
            ):
                raise _InvalidReport("Содержимое файла XLSX превышает допустимый размер.")
            if len({member.filename for member in members}) != len(members):
                raise _InvalidReport("Внутри файла XLSX есть повторяющиеся части.")

        workbook = load_workbook(
            BytesIO(content), read_only=True, data_only=False, keep_links=False
        )
        with closing(workbook):
            if len(workbook.worksheets) != 1:
                raise _InvalidReport("В XLSX должен быть один лист с машинами.")
            return _read_sheet(workbook.worksheets[0])
    except _InvalidReport:
        raise
    except Exception:
        # ZIP, XML and workbook errors can include the original cell data.
        raise _InvalidReport("Не удалось прочитать файл XLSX отчёта «Машины».") from None


def _read_sheet(sheet) -> tuple[DrivematicsRow, ...]:
    if (sheet.max_column or 0) > _MAX_COLUMNS or (sheet.max_row or 0) > _MAX_ROWS:
        raise _InvalidReport("Таблица XLSX превышает допустимый размер.")
    # A cached worksheet range can omit actual rows or columns.
    sheet.reset_dimensions()

    report_rows = []
    seen_vins: set[str] = set()
    with closing(sheet.iter_rows()) as rows:
        columns = _header_columns(next(rows, ()))
        for row_number, cells in enumerate(rows, start=2):
            if row_number > _MAX_ROWS or len(cells) > _MAX_COLUMNS:
                raise _InvalidReport("Таблица XLSX превышает допустимый размер.")
            if all(cell.value in (None, "") for cell in cells):
                continue

            raw_vin = _field_value(cells, columns["VIN"], "VIN", row_number)
            vin = (
                source_vin(raw_vin)
                if isinstance(raw_vin, str) and raw_vin.strip().isascii()
                else None
            )
            if not vin or len(set(vin)) == 1:
                raise _InvalidReport(f"Строка {row_number}. Укажите полный VIN.")
            if vin in seen_vins:
                raise _InvalidReport(f"Строка {row_number}. В отчёте повторяется VIN.")

            raw_mileage = _field_value(cells, columns["Пробег"], "Пробег", row_number)
            mileage = _mileage_km(raw_mileage, row_number)
            number = _optional_text(cells, columns.get("Номер"), "Номер", row_number)
            model = _optional_text(cells, columns.get("Модель"), "Модель", row_number)
            report_rows.append(DrivematicsRow(vin, mileage, number, model))
            seen_vins.add(vin)

    if not report_rows:
        raise _InvalidReport("В XLSX нет строк с машинами.")
    return tuple(report_rows)


def _header_columns(cells) -> dict[str, int]:
    if len(cells) > _MAX_COLUMNS:
        raise _InvalidReport("Таблица XLSX превышает допустимый размер.")
    columns = {}
    for index, cell in enumerate(cells):
        if not isinstance(cell.value, str):
            continue
        name = _COLUMN_NAMES.get(cell.value.strip().casefold())
        if name is None:
            continue
        if name in columns:
            raise _InvalidReport(f"В XLSX повторяется заголовок «{name}».")
        columns[name] = index

    for name in ("VIN", "Пробег"):
        if name not in columns:
            raise _InvalidReport(f"В XLSX отсутствует обязательный заголовок «{name}».")
    return columns


def _field_value(cells, index: int, name: str, row_number: int) -> object:
    if index >= len(cells):
        return None
    cell = cells[index]
    if cell.data_type in {"e", "f"}:
        raise _InvalidReport(f"Строка {row_number}. В поле «{name}» нужна ячейка со значением.")
    return cell.value


def _optional_text(cells, index: int | None, name: str, row_number: int) -> str:
    if index is None:
        return ""
    value = _field_value(cells, index, name, row_number)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _InvalidReport(f"Строка {row_number}. В поле «{name}» нужен текст.")
    return value


def _mileage_km(value: object, row_number: int) -> int:
    mileage = -1
    if type(value) is int:
        mileage = value
    elif isinstance(value, float) and value.is_integer():
        mileage = int(value)
    elif isinstance(value, str):
        digits = value.strip()
        if len(digits) <= 19 and digits.isascii() and digits.isdecimal():
            mileage = int(digits)

    if not 0 <= mileage <= _MAX_MILEAGE_KM:
        raise _InvalidReport(
            f"Строка {row_number}. Поле «Пробег» должно содержать целое число километров от нуля."
        )
    return mileage
