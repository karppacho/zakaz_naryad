from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from pypdf import PdfReader, PdfWriter
from test_one_c_pdf import printed_form

from zakaz.repair_attachment_plate import read_attachment_header
from zakaz.vehicle_attachment_docx import _W

ORDER = "Заказ-наряд № 111 от 10.12.2026"
PLATE = "А123ВС777"


def extract_attachment_plate(content):
    return read_attachment_header(content).plate


def word(*lines):
    root = ET.Element(_W + "document")
    body = ET.SubElement(root, _W + "body")
    for line in lines:
        p = ET.SubElement(body, _W + "p")
        for part in (line[:3], line[3:]):
            ET.SubElement(ET.SubElement(p, _W + "r"), _W + "t").text = part
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("word/document.xml", ET.tostring(root, encoding="utf-8"))
    return data.getvalue()


@pytest.mark.parametrize("make", [word, printed_form])
@pytest.mark.parametrize("field", [
    "Гос. №: А123ВС777",
    "Год выпуска: Гос.номер: А 123 ВС 777",
    "Автомобиль : Модель гос. номер: А123ВС777 VIN: Пробег 100",
    "Госномер: A123BC777",
])
def test_vehicle_field_in_order_header(make, field):
    assert extract_attachment_plate(make(ORDER, field, "Работы", "Замена А111ВС77")) == PLATE


def test_docx_label_and_plate_in_separate_paragraphs():
    assert extract_attachment_plate(word(ORDER, "Гос.номер:", "А 123 ВС 777", "Пробег:")) == PLATE


@pytest.mark.parametrize("make", [word, printed_form])
@pytest.mark.parametrize("lines", [
    ("Гос.номер: А123ВС777",),
    ("Ссылка на заказ-наряд № 111", "Гос.номер: А123ВС777"),
    (ORDER, "Автомобиль: А123ВС777"),
    (ORDER, "Комментарий: гос.номер: А123ВС777"),
    (ORDER, "Выполненные работы", "Гос.номер: А123ВС777"),
    (ORDER, "Гос.номер: А ВС 777"),
    (ORDER, "Гос.номер: А123ВС7777"),
    (ORDER, "Гос.номер: А123ВС777 / В111ВС77"),
    (ORDER, "Гос.номер: А123ВС777", "Гос.номер: В111ВС77"),
    (ORDER, "Гос.номер: А123ВС777", "Гос.номер: не читается"),
    (ORDER, "Гос.номер: А123ВС777", "Заказ-наряд № 222 от 10.12.2026"),
])
def test_no_label_guess_ambiguous_plate_or_multiple_orders(make, lines):
    assert extract_attachment_plate(make(*lines)) is None


@pytest.mark.parametrize("data", [b"", b"PKbroken", b"%PDF-1.6\ninvalid", b"unrelated content"])
def test_unreadable_originals_are_not_evidence(data):
    assert extract_attachment_plate(data) is None


@pytest.mark.parametrize("second", [None, "Гос.номер: В111ВС77", "Заказ-наряд № 222"])
def test_second_page_must_be_readable_and_not_conflict(second):
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(printed_form(ORDER, "Гос.номер: А123ВС777"))))
    if second is None:
        writer.add_blank_page(width=595, height=842)
    else:
        writer.append(PdfReader(BytesIO(printed_form(second))))
    pdf = BytesIO()
    writer.write(pdf)
    assert extract_attachment_plate(pdf.getvalue()) is None


def test_hidden_word_text_is_not_a_printed_plate():
    with ZipFile(BytesIO(word(ORDER, "Гос.номер: А123ВС777"))) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    field = list(root.iter(_W + "p"))[1]
    ET.SubElement(ET.SubElement(field.find(_W + "r"), _W + "rPr"), _W + "vanish")
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("word/document.xml", ET.tostring(root, encoding="utf-8"))
    assert extract_attachment_plate(data.getvalue()) is None
