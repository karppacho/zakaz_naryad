"""Validate the primary 1C text document for the «Автомобили» directory."""

import csv
import io
import re
from collections import Counter

from .contract_check_source import ContractSourceError
from .one_c_search import FleetVehicle

_COLUMNS = (
    ("код",),
    ("гос номер", "гос. номер", "госномер", "гос.номер"),
    ("модель",),
    ("стс", "свидетельство о регистрации", "свидетельство о регистрации тс"),
    ("vin", "идентификационный номер (vin)"),
    ("подразделение", "подразделение тс"),
    ("статус тс",),
)
_COLUMN_ALIASES = {alias: names[0] for names in _COLUMNS for alias in names}
_COMMENT = "комментарий"
_COUNT = r"(?:[0-9]{1,10}|[1-9][0-9]{0,2}(?:[ \u00a0\u202f][0-9]{3}){1,3})"
_TOTAL = re.compile(rf"(?:всего|итого|количество)(?: строк)?(?:\s*:\s*|\s+)({_COUNT})", re.I)


def _column_name(text: str) -> str:
    return " ".join(text.split()).casefold().replace("ё", "е")


def _columns(headers: list[str], *, current: bool, include_division: bool) -> tuple[int | None, ...]:
    indices = []
    for i, aliases in enumerate(_COLUMNS):
        matching = [index for index, name in enumerate(headers) if name in aliases]
        required = i in (0, 1, 2, 4) or (i == 3 and current) or (i == 5 and include_division)
        if len(matching) > 1 or (required and not matching):
            raise ContractSourceError(f"Справочник 1С: обязательные столбцы отсутствуют или неоднозначны ({aliases[0]})")
        indices.append(matching[0] if matching else None)
    return tuple(indices)


def _row_count(values: list[str], plate_index: int) -> int | None:
    present = [(index, cell.strip()) for index, cell in enumerate(values) if cell.strip()]
    if len(present) == 1:
        index, value = present[0]
        match = _TOTAL.fullmatch(value)
        if match:
            return int("".join(match[1].split()))
        if index == plate_index and re.fullmatch(_COUNT, value):
            return int("".join(value.split()))
    if len(present) == 2:
        (_, label), (_, value) = present
        if label.casefold().rstrip(":").removesuffix(" строк") in {"всего", "итого", "количество"}:
            if re.fullmatch(_COUNT, value):
                return int("".join(value.split()))
    return None


def _join_native_comment(values: list[str], records, width: int, column: int) -> list[str]:
    # 1C may emit raw line breaks inside a comment instead of quoting the TSV.
    # The final fragment must carry exactly the remaining fields.
    while True:
        fragment = next(records, None)
        if fragment is None:
            break
        if len(fragment) == width - column:
            return [*values[:column], "", *fragment[1:]]
        if len(fragment) > 1:
            break
    raise ContractSourceError("Справочник 1С: не подтверждены границы многострочного комментария")


def check_fleet_sample(rows: list[FleetVehicle], witness: dict) -> None:
    sample = witness["rows"]
    at_start, at_end = witness["atStart"], witness["atEnd"]
    if not sample:
        verified = not rows and at_start and at_end
    else:
        first_code = _value_key(sample[0][0], 0)
        start = next((index for index, row in enumerate(rows) if _value_key(row.code, 0) == first_code), -1)
        end = start + len(sample)
        # A final native window can overlap the earlier one all the way to
        # its first row. The enabled «В начало» control does not disprove it.
        verified = (start >= 0 and end <= len(rows) and (not at_start or start == 0)
                    and (end == len(rows) if at_end else end < len(rows)))
        if verified:
            for expected, row in zip(sample, rows[start:end], strict=True):
                actual = (row.code, row.registration, row.model, row.registration_certificate,
                          row.vin, row.division, row.vehicle_status)
                if any(value is not None and _value_key(value, index) != _value_key(cell or "", index)
                       for index, (value, cell) in enumerate(zip(expected, actual, strict=True))):
                    verified = False
                    break
    if not verified:
        raise ContractSourceError("Выгрузка не соответствует видимым строкам справочника «Автомобили»")


def _value_key(text: str, index: int) -> str:
    # 1C can group both a code and an STS with spaces in the visible form.
    # Compare characters without grouping, but do not change stored values.
    return ("" if index in (0, 3) else " ").join(text.split())


def parse_fleet_export(
    text: str, *, witness: dict, current: bool, include_division: bool,
) -> tuple[FleetVehicle, ...]:
    """Keep 1C codes as text and retain explicit blanks in all exported identity columns."""
    if "\x00" in text:
        raise ContractSourceError("Справочник 1С: недопустимый символ в текстовой выгрузке")
    try:
        records = csv.reader(io.StringIO(text.lstrip("\ufeff").strip("\r\n"), newline=""),
                             delimiter="\t", strict=True)
        header = next(records, [])
        if header == ["Автомобили"]:
            header = next(records, [])
        headers = [_column_name(value) for value in header]
        indices = _columns(headers, current=current, include_division=include_division)
        display_names = map(_column_name, witness["headers"])
        displayed = Counter(_COLUMN_ALIASES.get(name, name) for name in display_names)
        exported = Counter(_COLUMN_ALIASES.get(name, name) for name in headers)
        if displayed - exported:
            raise ContractSourceError("Справочник 1С: выгружены не все видимые столбцы")
        code_index, plate_index, *_ = indices
        comment_index = headers.index(_COMMENT) if headers.count(_COMMENT) == 1 else None
        multiline = False
        trailing_comment = False
        total = None
        rows = []
        codes = set()
        for values in records:
            count = _row_count(values, plate_index)
            if count is not None:
                if count != len(rows) or next(records, None) is not None:
                    raise ContractSourceError("Справочник 1С: итоговое количество строк не совпало")
                total = count
                break
            if len(values) != len(headers):
                if trailing_comment and (not values or (len(values) == 1 and not values[0].strip().isdecimal())):
                    multiline = True
                    continue
                if (comment_index is None or comment_index == len(headers) - 1
                        or code_index >= comment_index or len(values) != comment_index + 1
                        or not values[comment_index].strip()):
                    raise ContractSourceError("Справочник 1С: повреждена табличная строка")
                values = _join_native_comment(values, records, len(headers), comment_index)
                multiline = True
            trailing_comment = comment_index == len(headers) - 1 and bool(values[-1].strip())
            row = FleetVehicle(*(values[index].strip() if index is not None else None for index in indices))
            code_key = _value_key(row.code, 0)
            if not code_key or code_key in codes:
                raise ContractSourceError("Справочник 1С: пустой или повторяющийся код автомобиля")
            codes.add(code_key)
            rows.append(row)
    except csv.Error:
        raise ContractSourceError("Не удалось прочитать текстовую выгрузку справочника «Автомобили»") from None
    if multiline and total is None:
        raise ContractSourceError("Справочник 1С: для многострочных записей не подтверждён итоговый счётчик")
    check_fleet_sample(rows, witness)
    if include_division:
        return tuple(rows)
    return tuple(FleetVehicle(row.code, row.registration, row.model, row.registration_certificate, row.vin)
                 for row in rows)
