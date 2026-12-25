from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter

from zakaz.ocr import OCRUnavailable
from zakaz.supplier_pdf import _rows
from zakaz.vehicle_attachment_parse import (
    _native_table,
    _receipt,
    _vendor_layout,
    _vendor_materials,
    parse_attachment,
)

SOURCE = (Path(__file__).parents[1] / "examples" / "order_102.txt").read_text(encoding="utf-8")


def test_source_columns_reconcile_works_materials_and_total():
    text = SOURCE.replace("Итого материалов: 0 на сумму: 0,00", """№ Код Наименование Кол-во Ед.изм. Цена Всего
1 | FL-04 | Фильтр салона | 2 | шт | 37,50 | 75,00
Итого материалов: 2 на сумму: 75,00""").replace("по заказ-наряду: 6600,00", "по заказ-наряду: 6675,00")
    result = parse_attachment("ЗК.txt", text.encode("utf-16"))
    assert result.status == "parsed" and result.total == 6675 and result.order_number == "102"
    assert len(result.lines) == 3
    part = result.lines[-1]
    assert (part.kind, part.name, part.article, part.quantity, part.unit, part.price, part.amount) == (
        "material", "Фильтр салона", "FL-04", 2, "шт", Decimal("37.50"), 75)

    incomplete = text.replace("37,50 | 75,00", " | ")
    result = parse_attachment("ЗК.txt", incomplete.encode())
    assert result.status == "partial" and result.total == 6675
    assert result.lines[0].amount == 5000 and "строк" in result.detail
    assert result.lines[-1].article == "FL-04" and result.lines[-1].amount is None


def test_native_rows_keep_customer_materials_without_prices_or_invented_amounts():
    rows = [
        ["Перечень выполняемых работ:"],
        ["№ пп", "Артикул", "Наименование работы", "Цена н/ч", "Кол-во нормо- часов", "Кол", "Сумма"],
        ["1", "T01", "Ремонт", "500", "2", "1", "1000"],
        ["Итого:", "1000"],
        ["Используемые запасные части (материалы), оплачиваемые заказчиком:"],
        ["№ пп", "Артикул запчасти", "Наименование запчасти (материала)", "Ед. изм.", "Цена", "Кол-во", "Сумма"],
        ["1", "X-6", "Кольцо", "шт", "15", "2", "30"],
        ["Итого:", "30"],
        ["Используемые запасные части (материалы), принятые от заказчика:"],
        ["№ пп", "Артикул запчасти", "Наименование запчасти (материала)", "Ед. изм.", "Кол-во"],
        ["1", "O-5", "Масло", "л", "4"],
        ["СТОИМОСТЬ", "Общая сумма"],
        ["Итого", "1030"],
    ]
    d = _native_table(rows, ("26010199", date(2026, 1, 1)))
    assert d.status == "parsed" and d.total == 1030
    work, billed, supplied = d.lines
    assert work.quantity == 1 and work.amount == 1000 and work.price is None
    assert billed.amount == 30 and billed.article == "X-6"
    assert supplied.amount is None and supplied.price is None and "принятые от заказчика" in supplied.section
    assert _native_table(rows[:-1] + [["Итого", "999"]], ("1", date.today())).status == "partial"


def test_vehicle_folder_receipt_reconciles_russian_vat_form_with_zero_price_rows():
    document = """Приложение 5 к договору от 12.02.2025
Квитанция к заказ-наряду № 000009111 от 23.09.2026
Выполненные работы по заказ-наряду № 000009111 от 23.09.2026
Итого работ: 2 на сумму: 1 200,00 200,00
Расходные материалы
Итого материалов: 2 на сумму: 60,00 10,00
Итого по заказ-наряду : 1 260,00 210,00"""
    rows = [
        ["№", "Наименование", "Кол. оп.", "Норма", "н/ч", "Цена н/ч", "Всего", "в т.ч. НДС"],
        ["1", "2", "3", "4", "6", "7", "8", "9"],
        ["1", "Ремонт крышки", "1", "2,000", "Рубль", "600,00", "1 200,00", "200,00"],
        ["2", "Проверка", "1", "1,000", "Рубль", "0,00", "0,00", "0,00"],
        ["2", "на сумму:", "1 200,00", "200,00"],
        ["№", "Код", "Наименование", "Кол-во", "Ед.изм.", "Цена", "Всего", "в т.ч. НДС"],
        ["1", "F-010", "Крепёж", "2", "шт", "30,00", "60,00", "10,00"],
    ]
    result = _receipt(document, rows)
    assert result.status == "parsed" and result.order_date == date(2026, 9, 23) and result.total == 1260
    assert [(r.name, r.amount) for r in result.lines] == [("Ремонт крышки", 1200), ("Проверка", 0), ("Крепёж", 60)]
    assert result.lines[-1].article == "F-010" and result.lines[-1].quantity == 2
    assert _receipt(document, rows[:3] + rows[4:]).status == "partial"
    appendix = document.replace("к договору", "к заказ-наряду № 0000712")
    different_reference = _receipt(appendix, rows)
    assert different_reference.status == "partial" and different_reference.lines == result.lines
    assert different_reference.order_number == "000009111" and different_reference.total == 1260
    assert "0000712" in different_reference.detail and "000009111" in different_reference.detail
    second_order = _receipt(appendix + "\nКвитанция к заказ-наряду № 888 от 20.09.2026", rows)
    assert second_order.status == "partial" and second_order.order_number is None and second_order.total is None


def test_ocr_receipt_preserves_printed_parts_and_vat_without_inventing_article():
    document = """Квитанция к заказ-наряду № 000009111 от 23.09.2026
№ Наименование Кол. оп. Норма н/ч Цена н/ч Всего в т.ч. НДС
1 Ремонт крышки 1 2,000 Рубль 600,00 1 200,00 200,00
Итого работ: 1 на сумму: 1 200,00 200,00
Расходные материалы
№ Наименование Кол-во Ед.изм. Цена Всего в т.ч. НДС
1 Крепёж крышки 2 шт 30,00 60,00 10,00
Итого материалов: 2 на сумму: 60,00 10,00
Итого по заказ-наряду : 1 260,00 210,00"""
    result = _receipt(document, ocr=True)
    assert result.status == "partial" and result.total == 1260
    work, material = result.lines
    assert work.amount == 1200 and work.name == "Ремонт крышки"
    assert (material.name, material.quantity, material.price, material.amount, material.article) == (
        "Крепёж крышки", 2, 30, 60, None)
    assert "OCR" in result.detail and "Не подтверждён" not in result.detail


def test_printed_article_continuation_left_of_centered_column_title():
    section = [
        "  №         Номер             Наименование          Количество      Цена       Сумма",
        "  1        025CHA-       Фильтр гидравлический      1       шт     70,00      70,00",
        "           1506510",
        "                           Итого:    1      70,00",
    ]
    row, = _rows(section, materials=True, page_id="archive")
    assert row.article == "025CHA-1506510" and row.amount == 70


def test_vendor_materials_without_row_numbers_keep_decimal_quantities_and_empty_articles():
    section = ["     Номер                  Наименование         Количество           Цена       Сумма",
               "                  Антифриз                             7      л      180,00    1 260,00",
               "                  Масло АКПП                         0,5      л      750,00      375,00",
               "                         Итого:                      7,5                       1 635,00"]
    rows = _vendor_materials(section)
    assert [(r.name, r.article, r.quantity, r.amount) for r in rows] == [
        ("Антифриз", None, 7, 1260), ("Масло АКПП", None, Decimal("0.5"), 375)]


@pytest.mark.parametrize(("header", "body", "subtotal"), [
    ("№  Код работы  Наименование  Крат  Цена н/ч  Время  Стоим.  Скидка  Сумма",
     "1  A-1  Регулировка  2  1 000,00  200,00  1 800,00", "Итого:  200,00  1 800,00"),
    ("Код работы  Наименование  Крат  Коэф  Цена н/ч  Время  Стоим.  Сумма",
     "A-1  Регулировка  2  0,9  1 000,00  1 800,00", "Итого:  1 800,00"),
])
def test_printed_vendor_layout_preserves_rate_discount_and_coefficient(header, body, subtotal):
    document = "\n".join(("Заказ-наряд № ЗН-100-А", "Принят: 15.09.2026", "Выполненные работы",
                           header, body, subtotal, "Сумма документа: 1 800,00"))
    parsed = _vendor_layout(document)
    assert parsed.status == "parsed" and parsed.total == 1800 and parsed.order_number == "ЗН-100-А"
    assert parsed.order_date == date(2026, 9, 15)
    line, = parsed.lines
    assert (line.article, line.name, line.quantity, line.price, line.amount) == ("A-1", "Регулировка", 2, 1000, 1800)
    assert _vendor_layout(document.replace("Сумма документа: 1 800,00", "Сумма документа: 1 900,00")).status == "partial"


def test_preliminary_order_preserves_fully_discounted_and_regular_work():
    def fixed(cells):
        return "".join(f"{value:<{width}}" for value, width in zip(cells, (12, 30, 8, 8, 12, 10, 14, 14, 15)))
    document = "\n".join((
        "Дата приема заказа: 17.06.2023 16:30",
        "Предварительный заказ-наряд № ЗН-254",
        "Выполненные работы",
        fixed(("Код работы", "Наименование", "Крат", "Коэф", "Цена н/ч", "Время", "Стоим.", "Скидка", "Сумма")),
        fixed(("", "Промывка", "1", "1", "", "", "3 000,00", "3 000,00", "0,00")),
        fixed(("", "Замена масла", "1", "1", "", "", "2 000,00", "", "2 000,00")),
        "Итого:    3 000,00    2 000,00", "К оплате: 2 000,00 (Без НДС)"))
    parsed = _vendor_layout(document)
    assert parsed.status == "parsed" and parsed.total == 2000 and parsed.order_date == date(2023, 6, 17)
    assert parsed.order_number == "ЗН-254" and "предварительный" in parsed.detail
    assert [(r.name, r.price, r.amount) for r in parsed.lines] == [("Промывка", 3000, 0), ("Замена масла", 2000, 2000)]


def test_vendor_wraps_work_name_only_when_continuation_begins_in_same_column():
    document = """Заказ-наряд № ЗН-200
Принят: 13.10.2023
Выполненные работы
Код работы              Наименование                  Крат  Коэф  Цена н/ч   Время    Стоим.      Сумма
              Регулировка кнопки открывания              1     1                      2 500,00    2 500,00
              багажника
                                       Итого:                                                    2 500,00
К оплате: 2 500,00"""
    result = _vendor_layout(document)
    assert result.status == "parsed" and result.lines[0].name == "Регулировка кнопки открывания багажника"
    shifted = _vendor_layout(document.replace("              багажника", "багажника"))
    assert shifted.status == "partial" and shifted.lines[0].name == "Регулировка кнопки открывания"


def test_empty_corrupt_and_unknown_files_have_no_financial_values():
    for data in (b"", b"%PDF-1.4 damaged", b"unexpected bytes"):
        result = parse_attachment("Заказ-наряд.pdf", data)
        assert result.status == "unreadable" and result.total is None and not result.lines and result.detail


def test_multiple_document_numbers_never_share_one_reported_total():
    double = SOURCE + "\n" + SOURCE.replace("№ 102", "№ 987").replace("№102", "№987")
    result = parse_attachment("ЗК.txt", double.encode())
    assert result.status == "partial" and result.total is None and result.order_number is None
    assert result.lines and "несколько номеров" in result.detail


@pytest.mark.parametrize("scan_pdf", [False, True])
def test_images_and_scanned_pdf_use_only_local_ocr(monkeypatch, scan_pdf):
    out = BytesIO()
    if scan_pdf:
        document = PdfWriter()
        document.add_blank_page(width=320, height=400)
        document.write(out)
    else:
        Image.new("RGB", (50, 60), "white").save(out, format="JPEG")
    def ocr(scan, folder):
        assert scan.width > 0 and scan.height > 0
        return SOURCE

    monkeypatch.setattr("zakaz.vehicle_attachment_parse._ocr_page", ocr)
    result = parse_attachment("ЗК", out.getvalue())
    assert result.status == "partial" and "OCR" in result.detail
    assert result.total == 6600 and [line.amount for line in result.lines] == [5000, 1600]

    def unavailable(scan, folder):
        raise OCRUnavailable("Не найден локальный Tesseract")

    monkeypatch.setattr("zakaz.vehicle_attachment_parse._ocr_page", unavailable)
    result = parse_attachment("ЗК", out.getvalue())
    assert result.status == "unreadable" and "Tesseract" in result.detail and not result.lines


def test_multipage_scan_preserves_readable_rows_and_reports_unreadable_page(monkeypatch):
    out = BytesIO()
    Image.new("L", (120, 100), 255).save(out, format="TIFF", save_all=True, append_images=[Image.new("L", (190, 100))])
    def recognize(page, folder):
        if page.width != 120:
            raise OCRUnavailable("Страница не читается")
        return SOURCE
    monkeypatch.setattr("zakaz.vehicle_attachment_parse._ocr_page", recognize)
    result = parse_attachment("ЗК.tif", out.getvalue())
    assert result.status == "partial" and "страницы: 2" in result.detail and result.total == 6600


def test_russian_scan_with_installed_local_ocr():
    import os

    from PIL import ImageDraw, ImageFont

    if not os.environ.get("TESSDATA_PREFIX"):
        pytest.skip("Нужен настроенный комплект локального распознавания rus+eng")
    pytest.importorskip("tesserocr")
    for font_name in ("arial.ttf", "DejaVuSans.ttf"):
        try:
            font = ImageFont.truetype(font_name, 34)
            break
        except OSError:
            continue
    else:
        pytest.skip("Нужен шрифт с кириллицей для синтетического скана")
    image = Image.new("RGB", (1450, 630), "white")
    text = """Заказ-наряд № 267 от 01.01.2026
Наименование работ
1 Замена масла 1 800,00 800,00
Итого работ: 1 на сумму: 800,00
Расходные материалы
Итого материалов: 0 на сумму: 0,00
Итого по заказ-наряду: 800,00"""
    ImageDraw.Draw(image).multiline_text((35, 40), text, fill="black", font=font, spacing=22)
    data = BytesIO()
    image.save(data, format="PNG")
    result = parse_attachment("ЗК.png", data.getvalue())
    assert result.status == "partial" and "OCR" in result.detail
    work, = result.lines
    assert work.name.lower() == "замена масла" and work.amount == result.total == 800
