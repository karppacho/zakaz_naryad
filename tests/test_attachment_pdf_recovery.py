"""Synthetic one-page work grids with the section title printed after the subtotal."""

from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from zakaz import vehicle_attachment_parse as parser


def _print_form(*, preliminary=False, fault=None):
    heading = ("Предварительный " if preliminary else "") + "Заказ-наряд № ЗН-00127"
    date_line = "Дата приема заказа: 13.10.2023 08:15"
    amount = "3 500,00"
    rows = [
        ("Код работы", "Наименование", "Крат", "Коэф", "Цена н/ч", "Время", "Стоим.", "Сумма"),
        ("", "Замена масла", "2", "1", "", "", "1 000,00", "2 000,00"),
        ("", "Проверка", "1", "1", "", "", "1 500,00", "1 500,00"),
        ("Итого:", "", "", amount),
    ]
    if fault == "quantity":
        rows[1] = (*rows[1][:2], "3", *rows[1][3:])
    if fault == "subtotal":
        rows[-1] = (*rows[-1][:-1], "3 400,00")
    footer = [
        "Выполненные работы",
        "Стоимость работ: " + ("3 400,00" if fault == "work_total" else amount),
        "К оплате: " + ("4 500,00" if fault == "due" else amount) + " (Без НДС)",
        "Страница 1 / 2" if fault == "truncated" else "Страница 1 / 1",
    ]
    if fault == "two_numbers":
        footer.append("Заказ-наряд № ЗН-00999")
    if fault == "two_dates":
        footer.append("Дата приема заказа: 14.10.2023 09:00")
    if fault == "extra_amount":
        footer.append("К оплате: 3 500,00 (Без НДС)")
    if fault == "split_number":
        heading += " 98"

    text = [(date_line, 20, 620), (heading, 20, 595)]
    if fault == "split_preliminary":
        text.insert(1, ("Предварительный", 20, 608))
    if fault == "conflicting_date":
        text.insert(0, ("Принят: 15.10.2023", 20, 636))
    commands = []
    for i, row in enumerate(rows):
        y = 550 - 25 * i
        x = 20
        for value in row:
            if not (fault == "lost_row" and i == 2):
                commands.append(f"{x} {y - 4} 0.4 15 re f")
            if value:
                text.append((value, x + 5, y))
            x += 95
        commands.append(f"{x} {y - 4} 0.4 15 re f")
    text.extend((line, 20, 420 - i * 18) for i, line in enumerate(footer))
    # A small ToUnicode map keeps the actual PDF independent of installed fonts.
    alphabet = sorted(set("".join(value for value, _, _ in text)))
    codes = {ch: code for code, ch in enumerate(alphabet, 32)}
    cmap = DecodedStreamObject()
    mapping = "\n".join(f"<{code:02x}> <{ord(ch):04x}>" for ch, code in codes.items())
    cmap.set_data(("begincmap\n1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
                   f"{len(codes)} beginbfchar\n{mapping}\nendbfchar\nendcmap").encode())
    writer = PdfWriter()
    page = writer.add_blank_page(width=820, height=650)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Courier"),
                             NameObject("/ToUnicode"): writer._add_object(cmap)})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    for value, x, y in text:
        encoded = bytes(codes[char] for char in value).hex()
        commands.append(f"BT /F1 8 Tf {x} {y} Td <{encoded}> Tj ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(commands).encode())
    page[NameObject("/Contents")] = writer._add_object(stream.flate_encode())
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("preliminary", [False, True])
def test_recover_work_grid_from_pdf_without_ocr_or_filename(monkeypatch, preliminary):
    monkeypatch.setattr(parser, "_ocr_page", lambda *_: pytest.fail("Text layer must not need OCR"))
    result = parser.parse_attachment("anonymous", _print_form(preliminary=preliminary), allow_ocr=False)
    assert result.status == "parsed"
    assert (result.order_number, result.order_date, result.total) == ("ЗН-00127", date(2023, 10, 13), Decimal(3500))
    assert [(r.kind, r.name, r.quantity, r.price, r.amount) for r in result.lines] == [
        ("work", "Замена масла", 2, 1000, 2000), ("work", "Проверка", 1, 1500, 1500),
    ]
    assert result.detail.startswith(parser.RECOVERED_WORK_GRID)
    assert ("предварительный" in result.detail.casefold()) is preliminary


@pytest.mark.parametrize("fault", [
    "quantity", "subtotal", "work_total", "due", "truncated", "two_numbers", "two_dates", "split_number", "lost_row",
    "split_preliminary", "conflicting_date", "extra_amount",
])
def test_uncertain_work_grid_is_not_certified(fault):
    parsed = parser.parse_attachment("ЗН-00127.pdf", _print_form(fault=fault))
    assert parsed.status != "parsed"
