"""Verify the seven-column text emitted by 1C without opening a browser."""

import threading

import pytest

from zakaz import one_c_register as register
from zakaz.contract_check_source import ContractSourceError
from zakaz.fleet_store import _summary

COLUMNS = {
    "date": "дата заказ-наряда",
    "number": "номер",
    "plate": "гос. номер",
    "vin": "vin",
    "mileage": "пробег",
    "reason": "причина обращения (неисправности)",
    "total": "сумма ремонта итого",
}
SELECTED = tuple(COLUMNS.values())
HEADER = "\t".join(SELECTED)
FIRST = ["14.09.2025 9:05:00", "Т-101", "А123ВС000", "WVWZZZ1JZXW000001", "15 001", "", "1 001,25"]
SECOND = ["14.09.2025 9:14:00", "Т-102", "А123ВС000", "", "", "", ""]
UNINDEXED = ["15.09.2025 11:10:00", "Т-103", "", "", "", "", ""]


def source(*visible, end=False):
    rows = tuple(dict(zip(COLUMNS, values), works="not exported") for values in visible)
    return {
        "headers": [*SELECTED, "работы", "лишняя колонка"],
        "columns": {**COLUMNS, "works": "работы"},
        "rows": rows,
        "atStart": True,
        "atEnd": end,
    }


def document(*rows, header=HEADER):
    return "\n".join([header, *("\t".join(row) if isinstance(row, list) else row for row in rows), ""])


def parse(text, witness):
    return register._parse_register(text, witness, selected_columns=SELECTED)


def test_native_multiline_fields_and_literal_quotes_keep_the_register_projection():
    prefix = 'проверить "сигнал"'
    details = "а" * (510 - len(prefix))
    expected_reason = f"{prefix} {details}"
    reason = f'\n{prefix}\n\n{details}🙂\n"отдельная строка"\n'
    first = [*FIRST]
    first[5] = reason
    second = [*SECOND]
    second[3] = "WVWZZZ1JZXW0000\n00"
    second[5] = '"Дословная цитата"'
    visible = [*FIRST]
    visible[5] = expected_reason.replace(" ", "\u00a0")
    raw = "\ufeff" + document(first, second, UNINDEXED) + "\n"
    one, two = parse(raw, source(visible))
    assert (one.reason, one.vin, one.mileage, str(one.total), one.works) == (
        expected_reason, FIRST[3], 15001, "1001.25", (),
    )
    assert (two.reason, two.vin, two.mileage, two.total) == ('"Дословная цитата"', None, None, None)


def test_native_duplicate_with_another_plate_and_zero_padded_hour_is_rejected():
    duplicate = ["14.09.2025 09:05:00", FIRST[1], "М234ВС000", *FIRST[3:]]
    with pytest.raises(ContractSourceError, match="повторяется"):
        parse(document(FIRST, duplicate), source(FIRST))


def test_native_reason_whitespace_does_not_invalidate_cached_order_summary():
    single_line = [*FIRST]
    multiline = [*FIRST]
    single_line[5] = 'проверить "сигнал" повторно'
    multiline[5] = '\n проверить  "сигнал"\n\n повторно   '
    witness = source(single_line, end=True)
    original, = parse(document(single_line), witness)
    reexported, = parse(document(multiline), witness)
    assert _summary(original) == _summary(reexported)


def test_native_optional_values_and_unindexed_rows_count_towards_explicit_total():
    result = parse(document(FIRST, SECOND, UNINDEXED, "Всего строк: 3"), source(FIRST))
    assert [(row.number, row.mileage, row.total is None) for row in result] == [
        ("Т-101", 15001, False), ("Т-102", None, True),
    ]
    assert parse(document(), source(end=True)) == ()
    raw = register._parse_register(document(FIRST, SECOND, UNINDEXED), source(FIRST),
                                   selected_columns=SELECTED, include_unindexed=True)
    assert len(raw) == 3 and not raw[-1].plate and raw[-1].number == UNINDEXED[1]


def test_native_column_order_and_windows_line_endings_do_not_change_fields():
    order = [1, 0, 3, 5, 2, 4, 6]
    headers = "\t".join(SELECTED[index] for index in order)
    first = [*FIRST]
    first[5] = "начало\nконец"
    text = document(*(list(row[index] for index in order) for row in (first, SECOND)), header=headers)
    one, two = parse(text.replace("\n", "\r\n"), source(first))
    assert (one.number, one.reason, two.number) == ("Т-101", "начало конец", "Т-102")


@pytest.mark.parametrize("text", [
    document(FIRST, SECOND[:-1]),
    document(FIRST, SECOND).removesuffix("\n"),
    document(FIRST, SECOND) + "\n\n",
    document(FIRST, "\t".join(SECOND) + "\t".join(UNINDEXED)),
    document(FIRST, "\t".join(SECOND[:6]) + "\n" + "\t".join(UNINDEXED)),
    document(FIRST, SECOND, "Всего строк: 3"),
    document(FIRST, [*SECOND[:-1], "22,"]),
    document(FIRST, [*SECOND[:4], "опечатка", *SECOND[5:]]),
    document(FIRST, [SECOND[0], "", *SECOND[2:]]),
    document(FIRST, [*SECOND[:1], "Т-\n102", *SECOND[2:]]),
    document(FIRST, [*FIRST[:2], "А123ВС00", *FIRST[3:]]),
    document(FIRST, SECOND, header=HEADER + "\tработы"),
    document(FIRST, SECOND, header=HEADER.replace("vin", "пробег")),
])
def test_native_bad_rows_fail_without_using_partial_results(text):
    with pytest.raises(ContractSourceError):
        parse(text, source(FIRST))


def test_native_missing_visible_row_fails_even_when_other_records_are_valid():
    with pytest.raises(ContractSourceError):
        parse(document(FIRST, UNINDEXED), source(FIRST, SECOND))


def test_end_of_register_is_not_the_entire_register_if_previous_page_exists():
    witness = {**source(SECOND, end=True), "atStart": False}
    with pytest.raises(ContractSourceError):
        parse(document(SECOND), witness)
    assert len(parse(document(FIRST, SECOND), witness)) == 2


def test_order_register_exports_only_the_seven_verified_fields(monkeypatch):
    class Page:
        frames = ()

    witness = source(FIRST)
    witness.update(title="Заказ-наряд", prefix="form6")
    monkeypatch.setattr(register, "_list_field", lambda *args, **kwargs: object())
    monkeypatch.setattr(register, "_clear_bot_search", lambda *args: None)
    monkeypatch.setattr(register, "_read_source", lambda *args: witness)

    def export(page, *, selected_columns, column_headers, validate, **kwargs):
        assert selected_columns == SELECTED
        assert column_headers == tuple(witness["headers"])
        return validate(document(FIRST, SECOND))

    monkeypatch.setattr(register, "export_native_text", export)
    assert len(register.order_register(Page(), None, threading.Event())) == 2
    witness["columns"].pop("reason")
    monkeypatch.setattr(register, "export_native_text", lambda *args, **kwargs: pytest.fail("unverified export"))
    with pytest.raises(register.OneCReadError):
        register.order_register(Page(), None, threading.Event())
