"""Synthetic examples of a discounted work row and purchased materials."""
from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from zakaz.supplier_pdf import SupplierPDFError, _parse_pages, parse_supplier_pdf

ORDER = """ООО "УК ДЕМОСЕРВИС", ИНН 0000000000, КПП 000000000
Принят: 01.01.2026 09:00
Заказ-наряд № ЗН-100-ТЕСТ       Закрыт: 02.01.2026 10:30
Модель: Тестовая модель       Год выпуска:
VIN-номер: X0000000000000001      Цвет:
Гос.номер: А001АА777       Пробег: 1000 км
Причины обращения: Проверить двигатель
                     после прогрева.
Выполненные работы
  №      Код работы           Наименование       Крат    Стоим.    Скидка    Сумма
  1                      Работа один            2       100,00    40,00     160,00
                  Итого:     40,00       160,00
Запасные части и материалы
  №      Номер                Наименование       Количество     Цена       Сумма
  1      P-12            Материал               2,5    л       20,00      50,00
             0
  2                      Жидкость               1      л       25,00      25,00
                         специальная
                     Итого:    3,5      75,00
Сумма документа:     235,00    (в т.ч. НДС: 0,00)
В том числе скидка:       40,00
Страницa 1 / 1"""


def test_layout_preserves_printed_columns():
    d = _parse_pages([ORDER], "page")
    assert d.source_number == "ЗН-100-ТЕСТ"
    assert d.vin == "X0000000000000001"
    assert d.source_date == date(2026, 1, 1)
    assert d.source_reason == "Проверить двигатель\nпосле прогрева."
    assert (d.source_contractor, d.ocr_engine, d.pages) == ('ООО "УК ДЕМОСЕРВИС"', "pdf:demo_service", ["page"])
    work, = d.works
    assert (work.name, work.quantity, work.list_price, work.discount, work.price, work.amount) == (
        "Работа один", 2, 100, 40, 80, 160)
    a, b = d.materials
    assert (a.article, a.quantity, a.unit, a.price, a.amount) == ("P-120", Decimal("2.5"), "л", 20, 50)
    assert (b.article, b.name, d.total) == (None, "Жидкость специальная", 235)


def supplier_order_bytes(order=ORDER):
    pdf = PdfWriter()
    page = pdf.add_blank_page(width=900, height=1000)
    # A small Cyrillic font map keeps the synthetic PDF independent of OS fonts.
    codes = {ch: code for code, ch in enumerate(sorted(set(order) - {"\n"}), 32)}
    mappings = "\n".join(f"<{code:02x}> <{ord(ch):04x}>" for ch, code in codes.items())
    cmap = DecodedStreamObject()
    cmap.set_data((f"begincmap\n1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
                   f"{len(codes)} beginbfchar\n{mappings}\nendbfchar\nendcmap").encode())
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Courier"), NameObject("/ToUnicode"): pdf._add_object(cmap)})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): pdf._add_object(font)})})
    content = DecodedStreamObject()
    commands = []
    for i, line in enumerate(order.splitlines()):
        encoded = bytes(codes[ch] for ch in line).hex()
        commands.append(f"BT /F1 8 Tf 0 {900 - i * 20} Td <{encoded}> Tj ET")
    content.set_data("\n".join(commands).encode())
    page[NameObject("/Contents")] = pdf._add_object(content.flate_encode())
    buffer = BytesIO()
    pdf.write(buffer)
    return buffer.getvalue()


def test_read_real_pdf_text_layer(tmp_path):
    path = tmp_path / "renamed-original.pdf"
    path.write_bytes(supplier_order_bytes())
    assert parse_supplier_pdf(path, page_id="p") == _parse_pages([ORDER], "p")


@pytest.mark.parametrize("vin_line", ["", "VIN-номер: ?????      Цвет:"])
def test_optional_vin_does_not_block_pdf_intake(vin_line):
    draft = _parse_pages([ORDER.replace("VIN-номер: X0000000000000001      Цвет:", vin_line)], "page")
    assert draft.vin is None and draft.plate == "А001АА777"
    assert draft.total == 235 and not draft.uncertainties


def test_continuation_is_one_order():
    first, rest = ORDER.split("  2                      Жидкость")
    header = next(line for line in ORDER.splitlines() if "Количество" in line)
    d = _parse_pages([first + "Страница 1 / 2", header + "\n  2                      Жидкость"
                      + rest.replace("1 / 1", "2 / 2")], "page")
    assert d.total == 235 and len(d.materials) == 2


def test_no_complaint_does_not_require_review_of_performed_work():
    first, rest = ORDER.split("Причины обращения:")
    _, rest = rest.split("Выполненные работы", 1)
    d = _parse_pages([first + "Выполненные работы" + rest], "p")
    assert d.source_reason is None and not d.review_notes
    assert d.reason == "РАБОТА ОДИН"


def test_repeated_complaint_label_does_not_affect_performed_work():
    d = _parse_pages([ORDER.replace("после прогрева.", "Причины обращения: ТО ДВС")], "p")
    assert d.reason == "РАБОТА ОДИН" and not d.review_notes


@pytest.mark.parametrize(("original", "invalid"), [
    ("ИНН 0000000000", "ИНН 0000000001"),
    ("ЗН-100-ТЕСТ", "ЗН-100-ТЕСТ/2"),
    ("40,00     160,00", "41,00     160,00"),
    ("40,00       160,00", "40,00       159,00"),
    ("20,00      50,00", "21,00      50,00"),
    ("3,5      75,00", "3,5      74,00"),
    ("3,5      75,00", "2,5      75,00"),
    ("235,00", "234,00"),
    ("скидка:       40,00", "скидка:       39,00"),
    ("  2                      Жидкость", "  3                      Жидкость"),
    ("Страницa 1 / 1", "Страница 1 / 2"),
    ("Сумма документа:", "Заказ-наряд № ЗН-200-ТЕСТ\nСумма документа:"),
])
def test_invalid_or_incomplete_order_fails_as_a_whole(original, invalid):
    assert original in ORDER
    with pytest.raises(SupplierPDFError):
        _parse_pages([ORDER.replace(original, invalid)], "page")


def test_limits_compressed_page_before_text_extraction(tmp_path):
    pdf = PdfWriter()
    page = pdf.add_blank_page(width=400, height=500)
    content = DecodedStreamObject()
    content.set_data(b" " * (2 * 1024 * 1024 + 5))
    page[NameObject("/Contents")] = pdf._add_object(content.flate_encode())
    path = tmp_path / "large-stream.pdf"
    pdf.write(path)
    assert path.stat().st_size < 65536
    with pytest.raises(SupplierPDFError, match="поток"):
        parse_supplier_pdf(path, page_id="p")


def test_blank_and_encrypted_pdf(tmp_path):
    pdf = PdfWriter()
    pdf.add_blank_page(width=400, height=500)
    path = tmp_path / "empty.pdf"
    pdf.write(path)
    with pytest.raises(SupplierPDFError):
        parse_supplier_pdf(path, page_id="p")
    pdf.encrypt("test")
    pdf.write(path)
    with pytest.raises(SupplierPDFError, match="паролем"):
        parse_supplier_pdf(path, page_id="p")
