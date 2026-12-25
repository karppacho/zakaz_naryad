"""Verify the XLSX from «Автомобили → Ещё → Сохранить в Excel»."""

import logging
import re
from collections.abc import Iterator
from contextlib import closing
from itertools import chain

from openpyxl.cell.read_only import ReadOnlyCell

from .contract_check_source import ContractSourceError
from .driver_excel import (
    _check_cells,
    _check_container,
    _header_anchors,
    _read_book,
    _Row,
    _SheetRow,
)
from .one_c_fleet_export import _COLUMNS, _column_name, _row_count, _value_key, check_fleet_sample
from .one_c_search import FleetVehicle

_SUBJECT = "Автомобили"
_FIELDS = ("code", "registration", "model", "sts", "vin", "division", "status")
_ALIASES = {alias: field for field, names in zip(_FIELDS, _COLUMNS, strict=True) for alias in names}
_ALIASES.update({
    "марка/модель": "model",
    "серия стс": "sts_series",
    "номер стс": "sts_number",
    "не загружать штрафы": "fines",
    "не выгружать штрафы": "fines",
})
_VEHICLE_GROUPS = {"автомобили", "тс", "транспортное средство"}
_TITLES = {"автомобили", "список автомобилей"}
_ID_FIELDS = {"code", "registration", "sts", "sts_series", "sts_number", "vin"}

logger = logging.getLogger(__name__)


def _header_name(value: str) -> str:
    return _column_name(re.sub(r"[\u200b\ufeff\u00ad]", "", value))


def _labels(
    cells: _Row, anchors: dict[tuple[int, int], tuple[int, int]],
) -> tuple[dict[int, str], bool]:
    labels = {}
    blank_padding = False
    for cell in cells:
        position = (cell.row, cell.column)
        if anchors.get(position, position) != position:
            if cell.data_type != "e":
                raise ContractSourceError("Автомобили: конфликт заголовков внутри объединения XLSX.")
            blank_padding |= cell.value is None
            continue
        labels[cell.column] = _header_name(cell.value) if isinstance(cell.value, str) and cell.data_type != "e" else ""
    return labels, blank_padding


def _field(parent: str, leaf: str | None, *, grouped: bool) -> str | None:
    parent_field = _ALIASES.get(parent)
    if leaf is None:
        return None if grouped else parent_field
    leaf_field = _ALIASES.get(leaf)
    if not parent or parent in _VEHICLE_GROUPS:
        return leaf_field
    if parent_field == "sts" and leaf in {"серия", "номер"}:
        return "sts_series" if leaf == "серия" else "sts_number"
    if parent_field == leaf_field or leaf in {"значение", "наименование"}:
        return parent_field
    if parent_field == "sts" and leaf_field in {"sts_series", "sts_number"}:
        return leaf_field
    return None


def _read_headers(
    rows: Iterator[_SheetRow], positions: dict[str, tuple[int, ...]],
) -> tuple[int, int, bool, Iterator[_SheetRow]]:
    first, top, merges = next(rows)
    first_merges = [region for region in merges if region.min_row == first]
    top_labels, _ = _labels(top, _header_anchors(first, first_merges, subject=_SUBJECT))
    if len(top_labels) == 1 and next(iter(top_labels.values())) in _TITLES:
        if any(region.max_row != first for region in first_merges):
            raise ContractSourceError("Автомобили: объединение пересекает начало заголовков XLSX.")
        following = next(rows, None)
        if following is None:
            raise ContractSourceError("Автомобили: не найдены заголовки столбцов XLSX.")
        first, top, merges = following
        first_merges = [region for region in merges if region.min_row == first]

    anchors = _header_anchors(first, merges, subject=_SUBJECT)
    parents, blank_padding = _labels(top, anchors)
    last = first + bool(first_merges)
    leaves = {}
    if last != first:
        lower = next(rows, None)
        # A wholly empty second header row can consist only of vertical
        # merge padding, which the streaming reader ordinarily omits.
        if lower is not None and lower[0] == last:
            leaves, lower_padding = _labels(lower[1], anchors)
            blank_padding |= lower_padding
        elif any(region.max_row == last for region in first_merges) and not any(
            region.min_col < region.max_col for region in first_merges
        ):
            if lower is not None:
                # The first data row was read ahead while checking the header.
                rows = chain((lower,), rows)
        else:
            raise ContractSourceError("Автомобили: не подтверждена нижняя строка заголовков XLSX.")
    if any(region.max_row > last for region in merges):
        raise ContractSourceError("Автомобили: в данных XLSX есть объединённые ячейки.")

    groups = {region.min_col for region in first_merges if region.min_col < region.max_col}
    width = max(max(parents.keys() | leaves.keys(), default=0), max((col for _, col in anchors), default=0))
    for column in range(1, width + 1):
        _, anchor = anchors.get((first, column), (first, column))
        if anchor in parents and not parents[anchor]:
            continue
        field = _field(parents.get(anchor, ""), leaves.get(column), grouped=anchor in groups)
        if field:
            positions[field] = (*positions.get(field, ()), column)
    return last, width, blank_padding, rows


def _witness_fields(witness: dict) -> set[str]:
    headers = witness.get("headers", ())
    sample = witness.get("rows")
    if (
        not isinstance(headers, (tuple, list))
        or not all(isinstance(header, str) for header in headers)
        or not isinstance(sample, (tuple, list))
        or any(type(witness.get(flag)) is not bool for flag in ("atStart", "atEnd"))
        or any(
            not isinstance(row, (tuple, list)) or len(row) != len(_FIELDS)
            or not all(isinstance(value, str) for value in row[:3]) or not _value_key(row[0], 0)
            or any(value is not None and not isinstance(value, str) for value in row[3:])
            for row in sample
        )
    ):
        raise ContractSourceError("Автомобили: не подтверждена контрольная выборка видимых строк.")
    visible = {_ALIASES.get(_header_name(header)) for header in headers}
    return {field for index, field in enumerate(_FIELDS)
            if field in visible or any(row[index] is not None for row in sample)} | ({"fines"} & visible)


def _validate_columns(
    positions: dict[str, tuple[int, ...]], required: set[str],
) -> dict[str, int]:
    columns = {field: indices[0] for field, indices in positions.items()}
    if (
        any(len(indices) != 1 for indices in positions.values())
        or ("sts" in columns and ({"sts_series", "sts_number"} & columns.keys()))
        or ("sts_series" in columns and "sts_number" not in columns)
        or required - (columns.keys() | ({"sts"} if "sts_number" in columns else set()))
    ):
        raise ContractSourceError("Автомобили: обязательные столбцы XLSX отсутствуют или неоднозначны.")
    return columns


def _value(cell: ReadOnlyCell | None, field: str) -> str:
    if cell is None or cell.value is None:
        return ""
    if isinstance(cell.value, str):
        return cell.value.strip()
    if field in _ID_FIELDS and type(cell.value) is int and 0 <= cell.value < 10**15:
        value = str(cell.value)
        if re.fullmatch(r"0{2,64}", cell.number_format):
            return value.zfill(len(cell.number_format))
        if cell.number_format in {"General", "@", "0", "#,##0"}:
            return value
    raise ContractSourceError("Автомобили: неподтверждённый тип значения в столбце XLSX.")


def _read_vehicles(
    rows: Iterator[_SheetRow], *, last: int, width: int, blank_padding: bool, columns: dict[str, int], current: bool,
) -> list[FleetVehicle]:
    recognized = list(columns.values())
    blankable = {column for field, column in columns.items() if field not in {"code", "fines"}} if blank_padding else set()
    vehicles = []
    seen = set()
    for expected, (number, row, _) in enumerate(rows, last + 1):
        if number != expected or row[-1].column > width:
            raise ContractSourceError("Автомобили: повреждены границы табличной строки XLSX.")
        cells = {cell.column: cell for cell in row}
        _check_cells(row, recognized, blankable, subject=_SUBJECT)
        if len(cells) <= 2:
            values = [str(cells[col].value) if col in cells and cells[col].value is not None else ""
                      for col in range(1, width + 1)]
            total = _row_count(values, columns["registration"] - 1)
            if total is not None:
                if total != len(vehicles) or next(rows, None) is not None:
                    raise ContractSourceError("Автомобили: итоговое количество строк XLSX не совпало.")
                break
        if current and "fines" in columns:
            flag = cells.get(columns["fines"])
            value = None if flag is None else flag.value
            if value is not False and not (isinstance(value, str) and _column_name(value) == "нет"):
                # Distinguish an ignored filter from a different representation
                # of a boolean without reporting any workbook values.
                positive = value is True or (isinstance(value, str) and _column_name(value) == "да")
                kind = "yes" if positive else "empty" if value is None else "unknown"
                logger.info("1C fleet XLSX: fines flag=%s at sheet row=%d", kind, number)
                raise ContractSourceError("Автомобили: в XLSX не подтверждено «Не загружать штрафы: Нет».")
        projection = {field: _value(cells.get(columns.get(field)), field) if field in columns else None
                      for field in _FIELDS}
        if "sts_number" in columns:
            projection["sts"] = "".join(_value(cells.get(columns.get(field)), field)
                                        for field in ("sts_series", "sts_number"))
        vehicle = FleetVehicle(*(projection[field] for field in _FIELDS))
        code = _value_key(vehicle.code, 0)
        if not code or code in seen:
            raise ContractSourceError("Автомобили: пустой или повторяющийся код автомобиля в XLSX.")
        seen.add(code)
        vehicles.append(vehicle)
    return vehicles


def verify_fleet_excel(
    data: bytes, *, witness: dict, current: bool, include_division: bool,
) -> tuple[FleetVehicle, ...]:
    """Verify data against the same filtered grid, before accepting any rows."""
    positions = {}
    check = "filter"
    try:
        if current and witness.get("filterConfirmed") is not True:
            raise ContractSourceError("Автомобили: не подтверждён отбор «Не загружать штрафы: Нет».")
        check = "witness"
        required = _witness_fields(witness) | {"code", "registration", "model", "vin"}
        if current:
            required.add("sts")
        if include_division:
            required.add("division")
        expected_count = witness.get("expectedCount")
        if expected_count is not None and (type(expected_count) is not int or expected_count < 0):
            raise ContractSourceError("Автомобили: не подтверждено итоговое количество строк формы 1С.")
        check = "container"
        _check_container(data, subject=_SUBJECT)
        with closing(_read_book(data, subject=_SUBJECT)) as source:
            check = "headers"
            last, width, blank_padding, rows = _read_headers(source, positions)
            logger.info("1C fleet XLSX: header_rows=%d width=%d identified=%s required=%s",
                        last, width, positions, sorted(required))
            columns = _validate_columns(positions, required)
            check = "filter-coverage"
            if current and "fines" not in columns and expected_count is None and not (
                witness["atStart"] and witness["atEnd"] and not witness.get("scrollViewport")
            ):
                raise ContractSourceError("Автомобили: нет столбца штрафов XLSX и не подтверждён полный состав списка.")
            check = "rows"
            vehicles = _read_vehicles(
                rows, last=last, width=width, blank_padding=blank_padding, columns=columns, current=current,
            )
        logger.info("1C fleet XLSX: rows=%d sample=%d form_count=%s", len(vehicles),
                    len(witness["rows"]), expected_count)
        check = "count"
        if expected_count is not None and len(vehicles) != expected_count:
            raise ContractSourceError("Автомобили: количество строк XLSX не совпало с формой 1С.")
        if current and not vehicles:
            raise ContractSourceError("Автомобили: актуальный справочник XLSX пуст.")
        check = "sample"
        check_fleet_sample(vehicles, witness)
    except ContractSourceError:
        logger.info("1C fleet XLSX rejected: check=%s expected_columns=%s", check, positions)
        raise
    if include_division:
        return tuple(vehicles)
    return tuple(FleetVehicle(row.code, row.registration, row.model, row.registration_certificate, row.vin)
                 for row in vehicles)
