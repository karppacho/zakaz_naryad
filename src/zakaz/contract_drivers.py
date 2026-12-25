"""Read the drivers directory, never the vehicle status or generic comment field."""

import csv
import hashlib
import io
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from zakaz.contract_check_rules import _key as _driver_key
from zakaz.contract_check_rules import _name
from zakaz.contract_check_source import ContractSourceError, _clean, _direct_attempt, _key

_GROUP = "работа с задолженностью"
_DEBT = f"{_GROUP} → комментарий"
_TERMS = "условия работы"
_NAMES = ("фио", "наименование", "наименование водителя", "водитель")
_FIELDS = ("Водитель", "Условия работы", "Работа с задолженностью → Комментарий")


@dataclass(frozen=True)
class DriverExport:
    base: str
    attempt_id: str
    captured_at: datetime
    rows: tuple[tuple[str, str, str], ...]
    source_sha256: str
    expected_count: int | None = None

    def projection(self) -> bytes:
        # Keep only the three required columns, not phones, IDs, unrelated comments etc.
        data = io.StringIO(newline="")
        writer = csv.writer(data, delimiter="\t", lineterminator="\r\n")
        writer.writerow(_FIELDS)
        writer.writerows(self.rows)
        return data.getvalue().encode("utf-8")


def _header(value: str) -> str:
    name = _key(value)
    if re.fullmatch(r"ф\.?\s*и\.?\s*о\.?", name):
        return "фио"
    if re.fullmatch(rf"{_GROUP}\s*(?:[.:/→>]|->)\s*комментарий", name) or re.fullmatch(
        rf"комментарий\s*\({_GROUP}\)", name
    ):
        return _DEBT
    return name


def _headers(reader, form_headers: tuple[str, ...]) -> list[str]:
    headers = [_header(x) for x in next(reader, ())]
    if _GROUP in headers:
        # Native text documents can export a parent row and a leaf row.
        leaves = [_header(x) for x in next(reader, ())]
        if len(leaves) != len(headers):
            raise ContractSourceError("Водители: не подтверждены границы заголовков.")
        for i, leaf in enumerate(leaves):
            # Empty parent cells do not prove a merged group's extent. Only
            # the same column, or a full positional witness below, can do so.
            if leaf:
                headers[i] = _DEBT if headers[i] == _GROUP and leaf == "комментарий" else leaf
    if form_headers:
        # A flat «Комментарий» is only usable with a verified parent on the
        # grid and a position-for-position match of ALL output columns.
        proven = [_header(col) for col in form_headers]
        if _DEBT in headers:
            if headers != proven:
                raise ContractSourceError("Водители: столбец задолженности не совпал с формой.")
        elif ["комментарий" if h == _DEBT else h for h in proven] != headers:
            raise ContractSourceError("Водители: порядок полей выгрузки не совпал с формой.")
        headers = proven
    return headers


def _index(headers: list[str], name: str) -> int:
    if not name or headers.count(name) != 1:
        label = {_DEBT: _FIELDS[2], _TERMS: _FIELDS[1]}.get(name, "ФИО или контрольное поле")
        raise ContractSourceError(
            f"Водители: не подтверждён единственный столбец «{label}» "
            f"(matches={headers.count(name)}, columns={len(headers)}, comments={headers.count('комментарий')})."
        )
    return headers.index(name)


def verify_driver_export(
    text: str, *, base: str, attempt_id: str, captured_at: datetime,
    visible: tuple[tuple[str, ...], ...], columns: tuple[str, ...],
    form_headers: tuple[str, ...] = (), expected_count: int | None = None,
) -> DriverExport:
    """Verify one stable, unfiltered list against the same form's visible window."""
    _direct_attempt("drivers", base, attempt_id)
    if not visible or not columns or captured_at.utcoffset() is None or "\x00" in text:
        raise ContractSourceError("Водители: не подтверждены исходная форма и время выгрузки.")
    try:
        reader = csv.reader(io.StringIO(text.removeprefix("\ufeff").strip("\r\n"), newline=""),
                            delimiter="\t", strict=True)
        headers = _headers(reader, form_headers)
        fields = [_header(x) for x in columns]
        names = [name for name in _NAMES if name in fields]
        if len(names) != 1 or len(fields) != len(set(fields)):
            raise ContractSourceError("Водители: не подтверждено поле имени в форме.")
        driver = _index(headers, names[0])
        terms = _index(headers, _TERMS)
        debt = _index(headers, _DEBT)
        indices = [_index(headers, field) for field in fields]
        sample = tuple(tuple(_clean(x) for x in line) for line in visible)
        if not any(row[fields.index(names[0])] for row in sample if len(row) == len(fields)):
            raise ContractSourceError("Водители: нет видимого имени для сверки с выгрузкой.")
        rows = []
        window = []
        for row in reader:
            # csv.reader preserves quoted line breaks. Never splice incomplete
            # records: the next physical line may belong to a different person.
            if len(row) != len(headers) or not any(v.strip() for v in row):
                raise ContractSourceError(
                    "Водители: нарушена структура строк выгрузки "
                    f"(row={reader.line_num}, columns={len(row)}, expected_columns={len(headers)})."
                )
            window.append(tuple(_clean(row[i]) for i in indices))
            rows.append((_clean(row[driver]), row[terms], row[debt]))
    except (csv.Error, UnicodeError):
        raise ContractSourceError("Водители: ошибка чтения текстового документа.") from None
    if not any(tuple(window[i:i + len(sample)]) == sample for i, item in enumerate(window) if item == sample[0]):
        raise ContractSourceError("Водители: выгрузка не совпала с видимыми строками справочника.")
    if expected_count is not None and (type(expected_count) is not int or expected_count != len(rows)):
        raise ContractSourceError("Водители: количество строк не совпало со справочником.")
    return DriverExport(base, attempt_id, captured_at, tuple(rows), hashlib.sha256(text.encode()).hexdigest(),
                        expected_count)


def read_projection(raw: bytes) -> tuple[tuple[str, str, str], ...]:
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""), delimiter="\t", strict=True)
        if tuple(next(reader, ())) != _FIELDS:
            raise ContractSourceError("Водители: изменились поля справочника.")
        rows = tuple(tuple(row) for row in reader)
    except (csv.Error, UnicodeError):
        raise ContractSourceError("Водители: не удалось прочитать справочник.") from None
    if not rows or any(len(row) != 3 for row in rows):
        raise ContractSourceError("Водители: нарушена структура справочника.")
    return rows


def attach_driver_details(result: dict, directory: DriverExport) -> None:
    """Enrich after reconciliation. Never use a name to select a vehicle or contract."""
    if result["base"] != directory.base:
        raise ContractSourceError("Водители: справочник другой базы.")
    by_name = defaultdict(list)
    for name, terms, comment in directory.rows:
        if key := _name(name):
            by_name[key].append((_driver_key(name)[len(key):], terms, comment))

    def enrich(contract: dict) -> None:
        if contract["base"] != directory.base:
            raise ContractSourceError("Водители: договор другой базы.")
        key = _name(contract["driver"])
        candidates = by_name.get(key, [])
        terms = comment = ""
        if len(candidates) == 1:
            tag, work, debt = candidates[0]
            contract_tag = _driver_key(contract["driver"])[len(key):]
            if tag and contract_tag and tag != contract_tag:
                match = "not_found"
            else:
                terms, comment = work, debt
                match = "matched"
        elif candidates:
            match = "ambiguous"
        else:
            match = "not_found" if key else "missing_name"
        contract["driver_details"] = {"match": match, "work_conditions": terms, "debt_comment": comment}

    for vehicle in result["vehicles"]:
        if vehicle["outcome"] != "expired":
            continue
        for finding in vehicle["findings"]:
            if finding["outcome"] != "expired":
                continue
            for contract in finding["contracts"]:
                if contract["state"] == "expired":
                    enrich(contract)
