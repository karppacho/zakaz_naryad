from datetime import date
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from zakaz.vehicle_attachment_docx import parse_docx


def _order(total, material_amount, *, prefix=""):
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    doc = ET.Element("w:document", {"xmlns:w": namespace})
    body = ET.SubElement(doc, "w:body")

    def paragraph(parent, parts):
        p = ET.SubElement(parent, "w:p")
        for part in parts:
            ET.SubElement(ET.SubElement(p, "w:r"), "w:t").text = part

    paragraph(body, [prefix + "Заказ-наряд № ЗН-16-16", "Закрыт: 09.01.2025"])
    paragraph(body, ["Принят: 08.01.2025"])
    for rows in [
        [["№", "Код работы", "", "Наименование", "Крат", "Цена н/ч", "Время", "Стоим.", "Сумма"],
         ["1", "", "ТО комплекс", "", "2", "", "", "700,00", "1 400,00"],
         ["", "", "", "", "", "Итого:", "", "", "1 400,00"]],
        [["№", "Номер", "", "Наименование", "Количество", "", "Цена", "Сумма"],
         ["1", "A-12", "Антифриз", "", "1", "л", "180,00", material_amount],
         ["", "", "", "Итого:", "1", "", "", "180,00"], ["Сумма документа:", total]],
    ]:
        table = ET.SubElement(body, "w:tbl")
        for values in rows:
            row = ET.SubElement(table, "w:tr")
            for value in values:
                paragraph(ET.SubElement(row, "w:tc"), [value])
    target = BytesIO()
    with ZipFile(target, "w") as archive:
        archive.writestr("word/document.xml", ET.tostring(doc, encoding="utf-8"))
    return target.getvalue()


def test_preliminary_word_order_retains_warning_with_printed_total():
    order = parse_docx(_order("1 580,00", "180,00", prefix="Предварительный "))
    assert order.status == "parsed" and order.total == 1580
    assert "предварительный" in order.detail


def test_word_order_preserves_positions_units_and_printed_amounts():
    order = parse_docx(_order("1 580,00 (Без НДС)", "180,00"))
    assert (order.status, order.order_number, order.order_date, order.total) == (
        "parsed", "ЗН-16-16", date(2025, 1, 8), Decimal("1580"))
    work, part = order.lines
    assert (work.kind, work.name, work.quantity, work.price, work.amount) == ("work", "ТО комплекс", 2, 700, 1400)
    assert (part.kind, part.name, part.article, part.unit, part.amount) == ("material", "Антифриз", "A-12", "л", 180)


@pytest.mark.parametrize(("total", "amount"), [("1 500,00", "180,00"), ("1 580,00", "")])
def test_word_order_requires_reconciliation(total, amount):
    order = parse_docx(_order(total, amount))
    assert order.status == "partial" and order.detail
    if not amount:
        assert order.lines[-1].amount is None
