"""Validate text exports of the unfiltered 1C order register without browser I/O."""

import csv
import io

import pytest

from zakaz.contract_check_source import ContractSourceError
from zakaz.one_c_register import CompleteRegister, _parse_register

HEADERS = ["номер", "дата заказ-наряда", "тс", "пробег", "работы", "сумма", "причина обращения", "vin"]
COLUMNS = dict(zip(("number", "date", "plate", "mileage", "works", "total", "reason", "vin"), HEADERS))
ROW = ["Т-001", "15.11.2026 14:01:00", "A123BC799 - машина", "100 000", "замена фильтра", "1 234,50",
       "первая\nвторая строка", "wvwzzz1jzxw000001"]
SECOND = ["Т-002", "15.11.2026 15:01:00", "А123ВС799", "100001", "", "0", "", ""]
UNSUPPORTED = ["Т-003", "16.11.2026", "скрытый госномер", "", "", "", "", ""]
VISIBLE = {
    **dict(zip(COLUMNS, ROW)), "plate": "А123ВС799", "reason": "первая вторая строка", "vin": "WVWZZZ1JZXW000001",
}


def document(*rows, headers=HEADERS):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter="\t")
    writer.writerow(headers)
    writer.writerows(rows)
    return buffer.getvalue()


def source(*visible, start=True, end=False):
    return {"headers": HEADERS, "columns": COLUMNS, "rows": visible, "atStart": start, "atEnd": end}


def test_native_register_maps_reordered_columns_and_preserves_values():
    raw = document(*(list(reversed(row)) for row in (ROW, SECOND, UNSUPPORTED)), headers=list(reversed(HEADERS)))
    first, second = _parse_register(raw, source(VISIBLE))
    assert (first.plate, first.number, first.date, first.mileage, first.works, str(first.total), first.reason, first.vin) == (
        "А123ВС799", "Т-001", ROW[1], 100000, ("замена фильтра",), "1234.50", "первая вторая строка",
        "WVWZZZ1JZXW000001",
    )
    assert second.number == "Т-002" and second.reason == "" and second.vin is None


@pytest.mark.parametrize("raw", [
    document(ROW, SECOND[:-1]),
    document(ROW, SECOND, SECOND),
    document(ROW, [ROW[0], ROW[1].split()[0], *ROW[2:]]),
    document(ROW, SECOND, ["Всего строк: 99"]),
    document(ROW, SECOND, headers=[*HEADERS[:-1], "Договор"]),
    document(ROW, SECOND, headers=[*HEADERS[:-1], "тс"]),
    document(ROW, [SECOND[0], "не дата", *SECOND[2:]]),
    document(ROW, SECOND).replace("первая", "чужая"),
    document(ROW, SECOND).replace("000001", "000002"),
])
def test_native_register_rejects_malformed_foreign_truncated_or_duplicate_data(raw):
    with pytest.raises(ContractSourceError):
        _parse_register(raw, source(VISIBLE))


def test_native_register_requires_visible_rows_and_checks_known_edges_without_turning():
    assert len(_parse_register(document(SECOND, ROW, UNSUPPORTED), source(VISIBLE, start=False))) == 2
    with pytest.raises(ContractSourceError):
        _parse_register(document(ROW), source(VISIBLE))
    with pytest.raises(ContractSourceError):
        _parse_register(document(SECOND, ROW), source(VISIBLE))
    with pytest.raises(ContractSourceError):
        _parse_register(document(ROW, SECOND), source(VISIBLE, end=True))
    assert _parse_register(document(), source(start=True, end=True)) == ()
    with pytest.raises(ContractSourceError):
        _parse_register(document(), source(VISIBLE))


def test_native_register_checks_explicit_document_total():
    assert len(_parse_register(document(ROW, SECOND, UNSUPPORTED, ["Всего строк: 3"]), source(VISIBLE))) == 2


@pytest.mark.parametrize("extra", [(), (UNSUPPORTED,)])
def test_full_export_can_prove_presence_or_absence_of_unindexed_rows(extra):
    raw = document(ROW, SECOND, *extra)
    legacy = _parse_register(raw, source(VISIBLE))
    complete = _parse_register(raw, source(VISIBLE), include_unindexed=True)
    assert not isinstance(legacy, CompleteRegister)
    assert isinstance(complete, CompleteRegister)
    assert complete[:2] == legacy
    assert sum(not row.plate for row in complete) == len(extra)
    if extra:
        assert complete[-1].sort_key()[0].date().isoformat() == "2026-11-16"
