"""Read one complete native 1C print form without OCR or invented amounts."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256

from zakaz.domain import Draft, MaterialProposal, WorkLine, source_vin
from zakaz.one_c_pdf import _HEADING, _REGISTRATION
from zakaz.one_c_search import validated_plate
from zakaz.supplier_pdf import _CONTRACTOR, SupplierPDFError
from zakaz.vehicle_attachment_parse import _PDFIUM_LOCK, _identity, _num

_FORM_HEADING = re.compile(r"ЗАКАЗ[\s‐‑–—-]*НАРЯД\s+на\s+ремонт\s+автомобиля\s*№", re.I)
_WORK = "Перечень выполняемых работ:"
_PAID = "Используемые запасные части (материалы), оплачиваемые заказчиком:"
_CUSTOMER = "Используемые запасные части (материалы), принятые от заказчика:"
_TOTAL = ("СТОИМОСТЬ", "Общая сумма")
_WORK_COLUMNS = (
    "№ пп", "Артикул", "Наименование работы", "Исполнитель", "Цена н/ч",
    "Кол-во нормо-часов", "Кол", "% скидки", "% над- бавки", "Сумма",
)
_PART_COLUMNS = ("№ пп", "Артикул запчасти (материала)", "Наименование запчасти (материала)", "Ед. изм.")
_PAID_COLUMNS = (*_PART_COLUMNS, "Цена", "Кол-во", "% скидки", "Сумма скидки", "Сумма")
_CUSTOMER_COLUMNS = (*_PART_COLUMNS, "Кол-во")
_FORMAT = "Не удалось подтвердить комплектность печатной формы 1С."
_AMOUNTS = "В PDF 1С не сходятся суммы строк, разделов или общий итог."
_HALF_CENT = Decimal("0.005")
_PARTY_NAME = r'ООО ["«](?P<name>[А-ЯЁ]+(?:-[А-ЯЁ]+)*)["»]'
# Allowlist selector for this form, not a way to protect a secret.
_APPROVED_PARTY_FINGERPRINT = sha256("ооо демопарк\n0000000000".encode()).hexdigest()


class NativeOrderPDFError(SupplierPDFError):
    """The native PDF does not contain one unambiguous and complete order."""


def is_native_order_page(text: str) -> bool:
    """Recognize the start of this print form; completeness is checked separately."""
    start = text.lstrip()
    return bool(_FORM_HEADING.match(start) and _HEADING.match(start))


def _approved_contractor(preamble: str, customer: str) -> str | None:
    buyer = re.fullmatch(_PARTY_NAME, customer, re.I)
    executor = re.search(r"(?im)^Исполнитель:?[ \t]+(.*?)[ \t]*Дата начала работы:", preamble)
    if not buyer or not executor or executor[1].strip():
        return None

    name = buyer["name"].casefold()
    payers = re.finditer(rf"(?im)^Плательщик:[ \t]*{_PARTY_NAME},\s*ИНН\s+(?P<inn>\d{{10}})(?=\s*,|$)", preamble)
    payer = next((row for row in payers if row["name"].casefold() == name), None)
    if payer is None:
        return None

    fingerprint = sha256(f"ооо {name}\n{payer['inn']}".encode("utf-8")).hexdigest()
    return _CONTRACTOR if fingerprint == _APPROVED_PARTY_FINGERPRINT else None


def _require(condition, detail=_FORMAT):
    if not condition:
        raise NativeOrderPDFError(detail)


def _numeric(text: str, *, money=False) -> Decimal:
    value = _num(text)
    precision = 2 if money else 6
    _require(value is not None and 0 <= value < 10**12 and value.as_tuple().exponent >= -precision)
    return value


def _total_matches_rate(amount: Decimal, rate: Decimal, units: Decimal, discount=Decimal(0)) -> bool:
    # 1C computes with the unrounded rate, then prints rate and sum to kopecks.
    minimum = max(Decimal(0), rate - _HALF_CENT) * units - discount
    maximum = (rate + _HALF_CENT) * units - discount
    return minimum < amount + _HALF_CENT and amount - _HALF_CENT < maximum


def _work_row(cells, page_id):
    _, article, name, _, tariff, hours, qty, discount, markup, amount = cells
    _require(name)
    tariff, hours, qty = _numeric(tariff, money=True), _numeric(hours), _numeric(qty)
    amount = _numeric(amount, money=True)
    discount, markup = _numeric(discount or "0"), _numeric(markup or "0")
    _require(qty > 0 and discount <= 100 and not (discount and markup))
    billable_hours = hours * qty * (1 + (markup - discount) / 100)
    _require(_total_matches_rate(amount, tariff, billable_hours), _AMOUNTS)
    return WorkLine(name=name, quantity=qty, price=amount / qty, amount=amount, source_page=page_id,
                    part_codes=[article] if article else [], column_part_codes=[article] if article else [])


def _part_row(cells, *, paid):
    _, article, name, unit, *fields = cells
    _require(name and unit)
    if not paid:
        quantity = _numeric(fields[0])
        _require(quantity > 0)
        return MaterialProposal(name=name, article=article or None, unit=unit, quantity=quantity,
                                source="pdf:1c-order:customer")
    price, qty, percent, discount, total = fields
    price, qty = _numeric(price, money=True), _numeric(qty)
    discount_value = _numeric(discount or "0", money=True)
    amount = _numeric(total, money=True)
    percent_value = _numeric(percent or "0")
    _require(qty > 0 and percent_value <= 100 and (not percent_value or discount))
    _require(_total_matches_rate(amount, price, qty, discount_value), _AMOUNTS)
    if percent_value:
        _require(_total_matches_rate(discount_value, price, qty * percent_value / 100), _AMOUNTS)
    return MaterialProposal(name=name, article=article or None, unit=unit, quantity=qty, price=price, amount=amount,
                            pdf_discount=discount_value or None)


def _read_section(rows, heading, columns, page_id):
    _require(len(rows) >= 2 and rows[0] == (heading,))
    header = tuple(re.sub(r"\x02\s*", "-", cell) for cell in rows[1])
    _require(header == columns)
    result = []
    body = rows[2:]
    subtotal = None
    if heading != _CUSTOMER:
        _require(body and body[-1][0] == "Итого:")
        _, *totals = body[-1]
        _require(len(totals) == (1 if heading == _WORK else 2) and all(not value for value in totals[:-1]))
        # 1C leaves the paid-materials subtotal cell empty when that section has no rows.
        value = totals[-1]
        if not value and len(body) == 1 and heading == _PAID:
            value = "0"
        subtotal = _numeric(value, money=True)
        body = body[:-1]
    for index, cells in enumerate(body, 1):
        _require(len(cells) == len(columns) and cells[0] == str(index))
        if heading == _WORK:
            result.append(_work_row(cells, page_id))
        else:
            result.append(_part_row(cells, paid=heading == _PAID))
    if subtotal is not None:
        _require(sum((row.amount for row in result), Decimal(0)) == subtotal, _AMOUNTS)
    return result


def _table_rows(page, textpage):
    borders = defaultdict(set)
    text_objects = []
    rows = []
    for obj in page.get_objects(textpage=textpage, max_depth=1):
        left, bottom, right, top = obj.get_bounds()
        if obj.type == 2 and 0 < right - left <= 3 and top - bottom > 4:
            borders[round(bottom, 1), round(top, 1)].add(round((left + right) / 2, 1))
        elif obj.type == 1:
            value = " ".join(obj.extract().split())
            if value:
                center_y = (bottom + top) / 2
                text_objects.append(((left + right) / 2, center_y, value))
                if value in (_WORK, _PAID, _CUSTOMER):
                    rows.append((center_y, (value,)))
    for (bottom, top), edges in borders.items():
        if not 2 <= len(edges) <= 11:
            continue
        edges = sorted(edges)
        if len(edges) in (6, 10, 11):
            # A centered article can extend into the ordinal cell. Assign the
            # whole text object to a single cell; do not extract its clipped letters.
            in_row = sorted((obj for obj in text_objects if bottom + 1 < obj[1] < top - 1),
                            key=lambda obj: (-round(obj[1]), obj[0]))
            cells = tuple(" ".join(value for x, _, value in in_row if left <= x < right)
                          for left, right in zip(edges, edges[1:]))
        else:
            cells = tuple(" ".join(textpage.get_text_bounded(left + .5, bottom + 1, right - .5, top - 1).split())
                          for left, right in zip(edges, edges[1:]))
        if any(cells):
            rows.append(((bottom + top) / 2, cells))
    return [cells for _, cells in sorted(rows, reverse=True)]


def _parse_page(text, rows, page_id):
    text = text.replace("\r\n", "\n")
    _require(is_native_order_page(text))
    _require(sum(is_native_order_page(line) for line in text.splitlines()) == 1)
    number, day = _identity(text)
    _require(number and day)
    _require(rows and rows[0] == (_WORK,) and rows[-2] == _TOTAL and rows[-1][0] == "Итого" and len(rows[-1]) == 2)
    _require(rows.count((_WORK,)) == rows.count((_PAID,)) == rows.count((_CUSTOMER,)) == 1)
    paid, customer = rows.index((_PAID,)), rows.index((_CUSTOMER,))
    _require(paid < customer)
    works = _read_section(rows[:paid], _WORK, _WORK_COLUMNS, page_id)
    materials = _read_section(rows[paid:customer], _PAID, _PAID_COLUMNS, page_id)
    materials.extend(_read_section(rows[customer:-2], _CUSTOMER, _CUSTOMER_COLUMNS, page_id))
    total = _numeric(rows[-1][1], money=True)
    _require(sum((row.amount for row in works), Decimal(0))
             + sum((row.amount for row in materials if row.amount is not None), Decimal(0)) == total, _AMOUNTS)

    preamble = text.split(_WORK, 1)[0]
    registrations = list(_REGISTRATION.finditer(preamble))
    _require(len(registrations) == 1)
    plate_raw = registrations[0][1].strip()
    plate = validated_plate(plate_raw)
    _require(plate)
    customer_name = re.search(r"(?im)^Заказчик:[ \t]*(.*?)(?:[ \t]+Заказ закрыл:|$)", preamble)
    model = re.search(r"(?im)^Марка и модель ДТС:[ \t]*(.*?)(?:[ \t]+Цвет:|$)", preamble)
    vin = re.search(r"(?im)^VIN[ \t]*:[ \t]*(.*?)(?:[ \t]+Класс:|$)", preamble)
    mileage = re.search(r"(?im)\bПробег, км\.:[ \t]*([\d \u00a0\u202f]*)[ \t]*$", preamble)
    reason = re.search(r"(?im)^Причина обращения:[ \t]*(.*)\Z", preamble.strip(), re.S)
    _require(model and mileage and vin)
    mileage_text = "".join(mileage[1].split())
    customer_label = customer_name[1].strip() if customer_name else ""
    return Draft(source_number=number, source_date=day, source_customer=customer_label or None,
                 source_contractor=_approved_contractor(preamble, customer_label),
                 source_reason=(reason[1].strip() or None) if reason else None,
                 model=model[1].strip() or None, vin=source_vin(vin[1]), plate_raw=plate_raw, plate=plate,
                 mileage=int(mileage_text or "0") or None, works=works, materials=materials, total=total,
                 pages=[page_id], ocr_engine="pdf:1c-order")


def parse_native_order_pdf(data: bytes, *, page_id: str) -> Draft:
    """Parse an already isolated order page and require its printed totals to reconcile."""
    _require(data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF") and len(data) <= 12 * 1024 * 1024)
    import pypdfium2 as pdfium

    try:
        # A document per call is not enough: PDFium calls are unsafe across threads.
        with _PDFIUM_LOCK, pdfium.PdfDocument(data) as document:
            _require(len(document) == 1, "Для одного заказ-наряда 1С ожидается ровно одна страница PDF.")
            page = document[0]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_bounded()
                    _require(is_native_order_page(text))
                    return _parse_page(text, _table_rows(page, textpage), page_id)
                finally:
                    textpage.close()
            finally:
                page.close()
    except pdfium.PdfiumError as exc:
        raise NativeOrderPDFError(_FORMAT) from exc
