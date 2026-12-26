from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from zakaz import native_order_pdf as native
from zakaz.one_c_fill import prepare_fill
from zakaz.one_c_worker import OneCReadError

_ARTICLE = "987654321ABCDE.1234567890"
_HEADER = (
    "ЗАКАЗ-НАРЯД на ремонт автомобиля № TEST-100 от 08.12.2026",
    "Исполнитель: Дата начала работы: 08.12.2026",
    "Заказчик: Тестовый заказчик Заказ закрыл:",
    "Гос. №: А123ВС00",
    "Плательщик: Тестовый плательщик Пробег, км.: 12 345",
    "Марка и модель ДТС: Тест 1 Цвет:",
    "VIN : XTA210990Y2699999 Класс: 1",
    "Причина обращения: Плановое тестовое ТО",
)


def _native_fixture(*, paid_subtotal="4 707,69", include_paid=True, include_customer=True,
                    discounted=False, omit_total=False, header=_HEADER):
    rows = [
        (native._WORK,), native._WORK_COLUMNS,
        ("1", "W100", "Тестовая работа", "", "20,00", "2", "3", "", "", "120,00"),
        ("Итого:", "120,00"),
        (native._PAID,), native._PAID_COLUMNS,
    ]
    if include_paid:
        pricing = ("100,00", "2", "5", "10,00", "190,00") if discounted else ("784,62", "6", "", "", "4 707,69")
        rows.append(("1", _ARTICLE, "Тестовый материал", "л", *pricing))
    rows.extend([("Итого:", "", paid_subtotal), (native._CUSTOMER,), native._CUSTOMER_COLUMNS])
    if include_customer:
        rows.append(("1", "OWNER-1", "Тестовая деталь", "шт", "1"))
    total = "310,00" if discounted else "4 827,69" if include_paid else "120,00"
    if not omit_total:
        rows.extend([native._TOTAL, ("Итого", total)])

    values = "".join(header) + "".join(value for row in rows for value in row)
    codes = {character: code for code, character in enumerate(sorted(set(values)), 32)}
    mappings = "\n".join(f"<{code:02x}> <{ord(character):04x}>" for character, code in codes.items())
    cmap = DecodedStreamObject()
    cmap.set_data(("begincmap\n1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
                   f"{len(codes)} beginbfchar\n{mappings}\nendbfchar\nendcmap").encode())
    writer = PdfWriter()
    page = writer.add_blank_page(width=1300, height=800)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Courier"),
                             NameObject("/ToUnicode"): writer._add_object(cmap)})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})

    commands = []

    def add_text(value, x, y):
        encoded = bytes(codes[character] for character in value).hex()
        commands.append(f"BT /F1 8 Tf {x} {y} Td <{encoded}> Tj ET")

    for i, line in enumerate(header):
        add_text(line, 20, 780 - i * 15)
    for i, row in enumerate(rows):
        y = 630 - i * 25
        if len(row) == 1:
            add_text(row[0], 20, y)
            continue
        widths = [100] * len(row) if len(row) < 5 else [30, 80, 190, *([120] * (len(row) - 3))]
        x = 20
        for width, value in zip(widths, row, strict=True):
            commands.append(f"{x} {y - 4} 0.4 15 re f")
            if value:
                # The long centered article crosses the preceding border just like the native print.
                left = x + (width - len(value) * 4.8) / 2
                add_text(value, left, y)
            x += width
        commands.append(f"{x} {y - 4} 0.4 15 re f")

    content = DecodedStreamObject()
    content.set_data("\n".join(commands).encode())
    page[NameObject("/Contents")] = writer._add_object(content.flate_encode())
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_native_order_keeps_rows_and_printed_amount_at_rounded_rate():
    draft = native.parse_native_order_pdf(_native_fixture(), page_id="example")
    assert (draft.source_number, draft.source_date) == ("TEST-100", date(2026, 12, 8))
    assert draft.source_contractor is None
    assert draft.source_customer == "Тестовый заказчик"
    assert draft.source_reason == "Плановое тестовое ТО"
    assert draft.plate == "А123ВС00"
    assert draft.mileage == 12_345
    assert draft.vin == "XTA210990Y2699999"
    assert draft.works[0].part_codes == ["W100"]
    assert (draft.works[0].quantity, draft.works[0].price, draft.works[0].amount) == (3, 40, 120)
    paid, customer = draft.materials
    assert (paid.article, paid.unit, paid.quantity) == (_ARTICLE, "л", 6)
    assert (paid.price, paid.amount) == (Decimal("784.62"), Decimal("4707.69"))
    assert (customer.article, customer.unit, customer.quantity) == ("OWNER-1", "шт", 1)
    assert customer.price is customer.amount is None
    assert draft.total == Decimal("4827.69")


def test_native_order_distinguishes_empty_section_from_wrong_subtotal():
    empty = _native_fixture(paid_subtotal="", include_paid=False, include_customer=False)
    assert not native.parse_native_order_pdf(empty, page_id="empty").materials
    with pytest.raises(native.NativeOrderPDFError, match="суммы строк"):
        native.parse_native_order_pdf(_native_fixture(paid_subtotal="4 707,70"), page_id="incorrect")


def test_native_order_keeps_verified_printed_discount():
    draft = native.parse_native_order_pdf(_native_fixture(paid_subtotal="190,00", discounted=True), page_id="discount")
    paid = draft.materials[0]
    assert (paid.price, paid.quantity, paid.pdf_discount, paid.amount) == (100, 2, 10, 190)
    assert draft.total == 310


_TEST_PARTY_NAME = "ДЕМО-СЕРВИС"
_TEST_PARTY = f'ООО "{_TEST_PARTY_NAME}"'
_TEST_INN = "1234567890"


@pytest.mark.parametrize(("customer", "payer", "payer_inn", "executor", "approved"), [
    (_TEST_PARTY, _TEST_PARTY, _TEST_INN, "", True),
    (f"ооо «{_TEST_PARTY_NAME.lower()}»", f'ООО "{_TEST_PARTY_NAME}»', _TEST_INN, "", True),
    (_TEST_PARTY, _TEST_PARTY, "0000000000", "", False),
    (_TEST_PARTY, _TEST_PARTY, _TEST_INN + "1", "", False),
    (_TEST_PARTY, _TEST_PARTY, _TEST_INN, "Другая СТО", False),
    (_TEST_PARTY, 'ООО "ДРУГОЙ-ПАРТНЁР"', _TEST_INN, "", False),
    ('ООО "ДРУГОЙ-ПАРТНЁР"', _TEST_PARTY, _TEST_INN, "", False),
    (_TEST_PARTY + " доп. текст", _TEST_PARTY, _TEST_INN, "", False),
    (f"ООО {_TEST_PARTY_NAME}", _TEST_PARTY, _TEST_INN, "", False),
])
def test_native_template_uses_only_the_approved_header_only_profile(
    monkeypatch, customer, payer, payer_inn, executor, approved,
):
    fingerprint = sha256(f"ооо {_TEST_PARTY_NAME.lower()}\n{_TEST_INN}".encode("utf-8")).hexdigest()
    monkeypatch.setattr(native, "_APPROVED_PARTY_FINGERPRINT", fingerprint)
    header = list(_HEADER)
    header[1] = f"Исполнитель {executor} Дата начала работы: 08.12.2026"
    header[2] = f"Заказчик: {customer} Заказ закрыл:"
    header[4] = f"Плательщик: {payer}, ИНН {payer_inn}, КПП 000000000 Пробег, км.: 12 345"
    draft = native.parse_native_order_pdf(_native_fixture(header=header), page_id="approved-profile")
    if not approved:
        assert draft.source_contractor is None
        with pytest.raises(OneCReadError, match="не соответствует профилю"):
            prepare_fill(draft, test_save=True)
        return

    plan = prepare_fill(draft, test_save=True)
    assert plan.supplier_pdf and {issue.code for issue in plan.issues} == {"vehicle_unmapped"}
    assert plan.header.station == "ДЕМОСЕРВИС" and plan.header.warehouse == "ЦЕНТРАЛЬНЫЙ СКЛАД"
    assert plan.header.operation == "Ремонт на своем СТО"
    assert plan.header.contractor is plan.header.contract is plan.header.price_type is None
    assert not plan.works and not plan.materials and plan.payable_total == 0
    assert draft.total == Decimal("4827.69") and len(draft.materials) == 2


def test_native_order_rejects_truncated_and_bundled_documents():
    with pytest.raises(native.NativeOrderPDFError, match="комплектность"):
        native.parse_native_order_pdf(_native_fixture(omit_total=True), page_id="truncated")

    writer = PdfWriter()
    page = PdfReader(BytesIO(_native_fixture())).pages[0]
    writer.add_page(page)
    writer.add_page(page)
    buffer = BytesIO()
    writer.write(buffer)
    with pytest.raises(native.NativeOrderPDFError, match="ровно одна страница"):
        native.parse_native_order_pdf(buffer.getvalue(), page_id="bundled")
