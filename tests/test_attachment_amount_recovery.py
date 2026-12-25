"""Reconcile printed receipt amounts without inferring missing prices or section totals."""

from decimal import Decimal

import pytest

from zakaz.vehicle_attachment_docx import _read_section
from zakaz.vehicle_attachment_parse import _receipt

_RECEIPT = "Квитанция к заказ-наряду № 321 от 10.01.2026"
_PART_HEADER = ["№", "Наименование", "Кол-во", "Ед.изм.", "Цена", "Всего", "в т.ч. НДС"]
_WORK_HEADER = ["№", "Наименование", "Кол. оп.", "Норма", "н/ч", "Цена н/ч", "Всего", "в т.ч. НДС"]
_INVOICE = "Расходная накладная к заказ-наряду № 321 от 10.01.2026"
_PARTS = [_PART_HEADER, ["1", "Крепёж", "2", "шт", "30,00", "60,00", "0,00"]]
_PARTS_TEXT = f"""{_RECEIPT}
{_INVOICE}
{" ".join(_PART_HEADER)}
1 Крепёж 2 шт 30,00 60,00 0,00
Итого материалов: 2 на сумму: 60,00 0,00
Итого по заказ-наряду : 60,00 0,00"""


def test_invoice_without_a_work_section_has_no_work_subtotal():
    result = _receipt(_PARTS_TEXT, _PARTS)
    assert result.status == "parsed" and result.total == 60
    assert [(line.kind, line.quantity, line.amount) for line in result.lines] == [("material", 2, 60)]


@pytest.mark.parametrize(("old", "new"), [
    (_INVOICE, ""),
    (_INVOICE, _INVOICE.replace("10.01", "11.01")),
    (_INVOICE, _INVOICE.replace("321", "322")),
    (_INVOICE, "Выполненные работы по заказ-наряду № 321 от 10.01.2026\n" + _INVOICE),
    (_INVOICE, "Итого работ: 1 на сумму: 10,00 0,00\n" + _INVOICE),
    ("Итого материалов: 2", "Итого материалов: 3"),
    ("на сумму: 60,00", "на сумму: 61,00"),
    ("на сумму: 60,00", "на сумму: 60,009"),
    ("наряду : 60,00", "наряду : 61,00"),
])
def test_incomplete_or_conflicting_parts_invoice_stays_partial(old, new):
    assert _receipt(_PARTS_TEXT.replace(old, new), _PARTS).status == "partial"


def test_absent_work_rows_are_not_proof_of_absent_work_section():
    assert _receipt(_PARTS_TEXT, [_WORK_HEADER, *_PARTS]).status == "partial"
    assert _receipt(_PARTS_TEXT, _PARTS, ocr=True).status == "partial"


_FREE = ["2", "Проверка", "1", "1,000", "Рубль", "", "0,00", "0,00"]
_PAID = ["1", "Регулировка", "1", "1,000", "Рубль", "60,00", "60,00", "0,00"]
_WORK_TEXT = f"""{_RECEIPT}
Выполненные работы по заказ-наряду № 321 от 10.01.2026
{" ".join(_WORK_HEADER)}
{" ".join(_PAID)}
{" ".join(filter(None, _FREE))}
Итого работ: 2 на сумму: 60,00 0,00
Итого по заказ-наряду : 60,00 0,00"""


def test_printed_zero_work_and_zero_vat_preserve_an_absent_rate():
    result = _receipt(_WORK_TEXT, [_WORK_HEADER, _PAID, _FREE])
    assert result.status == "parsed" and result.total == 60
    assert result.lines[-1].price is None and result.lines[-1].amount == 0


def test_missing_rate_for_a_paid_work_is_not_derived_from_balanced_totals():
    line = _FREE.copy()
    line[6] = "10,00"
    text = (_WORK_TEXT.replace(" ".join(filter(None, _FREE)), " ".join(filter(None, line)))
            .replace("на сумму: 60,00", "на сумму: 70,00").replace("наряду : 60,00", "наряду : 70,00"))
    result = _receipt(text, [_WORK_HEADER, _PAID, line])
    assert result.status == "partial" and result.total == 70 and result.lines[-1].price is None


@pytest.mark.parametrize(("column", "value"), [
    (2, ""), (3, ""), (4, ""), (5, "?"), (5, "12,00"), (6, ""), (7, ""), (7, "1,00"),
])
def test_unverified_zero_work_remains_partial(column, value):
    line = _FREE.copy()
    line[column] = value
    text = _WORK_TEXT.replace(" ".join(filter(None, _FREE)), " ".join(filter(None, line)))
    assert _receipt(text, [_WORK_HEADER, _PAID, line]).status == "partial"


@pytest.mark.parametrize(("old", "new"), [
    ("Рубль 0,00 0,00", "Рубль 40,00 0,00 0,00"),
    ("Итого работ: 2", "Итого работ: 1"),
    ("на сумму: 60,00", "на сумму: 61,00"),
    (_RECEIPT, "Приложение 1 к заказ-наряду № 322 от 10.01.2026\n" + _RECEIPT),
])
def test_other_receipt_conflicts_survive_a_printed_zero_work(old, new):
    assert _receipt(_WORK_TEXT.replace(old, new), [_WORK_HEADER, _PAID, _FREE]).status == "partial"


def test_word_section_total_does_not_override_a_contradictory_unit_price():
    fields = {"№": 0, "номер": 1, "наименование": 2, "количество": 3, "цена": 5, "сумма": 6}
    rows = [{0: "1", 2: "Жидкость", 3: "0,5", 4: "л", 5: "90,00", 6: "90,00"},
            {2: "Итого:", 3: "1", 6: "90,00"}]
    lines, issues = _read_section(rows, fields, "material")
    assert issues and (lines[0].quantity, lines[0].price, lines[0].amount) == (Decimal("0.5"), 90, 90)
