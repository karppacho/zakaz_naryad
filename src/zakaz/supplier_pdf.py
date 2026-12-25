"""Read the contractor's printed order from its embedded PDF text layer."""
import re
import zlib
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from pypdf import PdfReader
from pypdf.generic import ArrayObject, IndirectObject, StreamObject

from zakaz.domain import Draft, MaterialProposal, WorkLine, source_vin

_CONTRACTOR = 'ООО "УК ДЕМОСЕРВИС"'
_WORK = "Выполненные работы"
_PARTS = "Запасные части и материалы"
_WORK_HEADER = ["№", "Код работы", "Наименование", "Крат", "Стоим.", "Скидка", "Сумма"]
_PARTS_HEADER = ["№", "Номер", "Наименование", "Количество", "Цена", "Сумма"]
_FOOTER = re.compile(r"Страниц[аa]\s+(\d+)\s*/\s*(\d+)", re.I)
_MONEY = re.compile(r"(?:\d{1,3}(?: \d{3})+|\d{1,12}),\d{2}")
_QUANTITY = re.compile(r"\d{1,9}(?:,\d{1,3})?")
_ARTICLE = re.compile(r"[A-Za-zА-Яа-яЁё0-9._/\-]{1,100}")
_CENT = Decimal("0.01")
_FORMAT_ERROR = "Не удалось прочитать печатную форму заказ-наряда УК ДЕМОСЕРВИС."
_TOTAL_ERROR = "В PDF не сходятся строки, скидки или итог заказ-наряда."


class SupplierPDFError(ValueError):
    """Safe explanation for a document which cannot be imported in full."""


def _require(condition, message=_FORMAT_ERROR):
    if not condition:
        raise SupplierPDFError(message)


def _number(text, *, money=False):
    _require((_MONEY if money else _QUANTITY).fullmatch(text))
    return Decimal(text.replace(" ", "").replace(",", "."))


def _fields(line):
    """Layout mode separates printed cells by spaces and preserves thousands groups."""
    return re.split(r" {2,}", line.strip())


def _single(pattern, text):
    values = re.findall(pattern, text, flags=re.M)
    _require(len(values) == 1)
    return values[0]


def _rows(section, *, materials, page_id):
    header = _PARTS_HEADER if materials else _WORK_HEADER
    _require(section and _fields(section[0]) == header)
    rows = []
    # The number and article are centred, but the description column is left-aligned.
    name_col = None
    number_col_end = section[0].index(header[1])
    # Both the row number and the article are centred in their own cells.
    # A wrapped article can start left of the word "Номер" in the heading.
    row_number_end = (section[0].index("№") + 1 + number_col_end) // 2
    for line in section[1:-1]:
        cells = _fields(line)
        if cells == header:  # Header repeated at a physical page break.
            name_col = None
            continue
        position = len(line) - len(line.lstrip())
        if position >= row_number_end:
            _require(rows and name_col is not None)
            suffix, description = line[:name_col].strip(), line[name_col:].strip()
            if suffix:
                _require(materials and rows[-1].article and _ARTICLE.fullmatch(suffix))
                rows[-1].article += suffix
            if description:
                _require(not line[name_col].isspace() and len(_fields(description)) == 1)
                rows[-1].name += " " + description
            continue
        _require(cells[0] == str(len(rows) + 1))
        # In both tables the final four cells follow the description.
        _require(len(cells) in (6, 7))
        name = cells[-5]
        number_or_code = cells[1] if len(cells) == 7 else None
        fields = list(re.finditer(r"\S+(?: \S+)*", line))
        start = fields[-5].start()
        _require(start > number_col_end)
        _require(name_col is None or abs(start - name_col) <= 1)
        name_col = start
        quantity = _number(cells[-4])
        _require(quantity > 0)
        amount = _number(cells[-1], money=True)
        if materials:
            _require(not number_or_code or _ARTICLE.fullmatch(number_or_code))
            unit, price = cells[-3], _number(cells[-2], money=True)
            _require(re.fullmatch(r"[А-Яа-яЁёA-Za-z][А-Яа-яЁёA-Za-z0-9./³²-]{0,12}", unit))
            _require((price * quantity).quantize(_CENT, rounding=ROUND_HALF_UP) == amount, _TOTAL_ERROR)
            rows.append(MaterialProposal(name=name, article=number_or_code, quantity=quantity,
                                         unit=unit, price=price, amount=amount))
        else:
            listed = _number(cells[-3], money=True)
            discount = _number(cells[-2], money=True)
            _require((listed * quantity - discount).quantize(_CENT, rounding=ROUND_HALF_UP) == amount,
                     _TOTAL_ERROR)
            rows.append(WorkLine(name=name, quantity=quantity, price=amount / quantity, amount=amount,
                                 list_price=listed, discount=discount, source_page=page_id))
    totals = _fields(section[-1])
    _require(len(totals) == 3 and totals[0] == "Итого:")
    first_total = sum(row.quantity if materials else row.discount for row in rows)
    _require(first_total == _number(totals[1], money=not materials), _TOTAL_ERROR)
    _require(sum(row.amount for row in rows) == _number(totals[2], money=True), _TOTAL_ERROR)
    return rows


def _parse_pages(pages, page_id):
    lines = []
    for index, text in enumerate(pages, 1):
        page_lines = [line.replace("\xa0", " ").replace("\u202f", " ") for line in text.splitlines() if line.strip()]
        footers = [m.groups() for line in page_lines if (m := _FOOTER.fullmatch(line.strip()))]
        _require(footers == [(str(index), str(len(pages)))], "Проверьте комплектность страниц PDF заказ-наряда.")
        lines.extend(line for line in page_lines if not _FOOTER.fullmatch(line.strip()))
    headings = [line.strip() for line in lines]
    _require(headings.count(_WORK) == headings.count(_PARTS) == 1)
    jobs, parts = headings.index(_WORK), headings.index(_PARTS)
    total_lines = [i for i, line in enumerate(headings) if line.startswith("Сумма документа:")]
    _require(len(total_lines) == 1 and 0 < jobs < parts < total_lines[0])
    preamble = "\n".join(headings[:jobs])
    _require(re.search(r'^ООО ["«]УК ДЕМОСЕРВИС["»],\s*ИНН\s+0000000000(?=,|$)', preamble, re.M))
    _require(sum(bool(re.search(r"Заказ-наряд\s+№", line)) for line in headings) == 1)
    number = _single(r"^Заказ-наряд[ \t]+№[ \t]*(ЗН-[А-ЯA-Z0-9]+(?:-[А-ЯA-Z0-9]+)*)(?=[ \t]+Закрыт:|$)", preamble)
    date = datetime.strptime(_single(r"^Принят:\s*(\d{2}\.\d{2}\.\d{4})\b", preamble), "%d.%m.%Y").date()
    model = _single(r"^Модель:[ \t]*(.*?)[ \t]+Год выпуска:", preamble).strip()
    vin = re.search(r"^VIN-номер:[ \t]*(.*?)[ \t]+Цвет:", preamble, re.M)
    plate, mileage = _single(r"^Гос\.номер:[ \t]*(.*?)[ \t]+Пробег:[ \t]*([\d \u00a0\u202f]*)км$", preamble)
    mileage_digits = "".join(mileage.split())
    # Keep the optional complaint for audit only. Work rows define the 1C reason.
    reason = preamble.partition("Причины обращения:")[2].strip()
    works = _rows(lines[jobs + 1:parts], materials=False, page_id=page_id)
    materials = _rows(lines[parts + 1:total_lines[0]], materials=True, page_id=page_id)
    ending = "\n".join(headings[total_lines[0]:])
    total = _number(_single(r"^Сумма документа:[ \t]*([\d ]+,\d{2})(?=[ \t(]|$)", ending).strip(), money=True)
    discount = _number(_single(r"^В том числе скидка:[ \t]*([\d ]+,\d{2})$", ending).strip(), money=True)
    _require(total == sum(row.amount for row in [*works, *materials])
             and discount == sum(row.discount for row in works), _TOTAL_ERROR)
    return Draft(source_number=number, source_date=date, source_contractor=_CONTRACTOR,
                 source_reason=reason or None, model=model or None, vin=source_vin(vin[1]) if vin else None,
                 plate_raw=plate, plate=plate, mileage=int(mileage_digits or "0") or None,
                 works=works, materials=materials, total=total, pages=[page_id], ocr_engine="pdf:demo_service")


def _check_streams(reader):
    # This printed format uses classic xref tables and plain or Flate streams.
    # Bound decompression *before* allowing pypdf to decode text or font streams.
    remaining = 2 * 1024 * 1024
    sizes = {}
    _require(sum(map(len, reader.xref.values())) <= 10000 and not reader.xref_objStm)
    for generation, objects in reader.xref.items():
        for number in objects:
            if number == 0:
                continue
            obj = reader.get_object(IndirectObject(number, generation, reader))
            if not isinstance(obj, StreamObject):
                continue
            # pypdf exposes only decoded bytes through get_data(); _data still
            # contains exactly the bounded file data read from this source.
            encoded = obj._data
            encoding = obj.get("/Filter")
            if encoding is None:
                size = len(encoded)
            else:
                _require(encoding == "/FlateDecode" and "/DecodeParms" not in obj)
                inflater = zlib.decompressobj()
                size = len(inflater.decompress(encoded, remaining + 1))
                _require(inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail,
                         "Повреждённый или слишком большой поток данных в PDF.")
            _require(size <= remaining, "PDF слишком сложен для чтения.")
            remaining -= size
            sizes[id(obj)] = size
    return sizes


def checked_pdf(source, *, max_pages: int, page_limit_error: str):
    """Check the existing size, xref and decompression limits before reading any page."""
    size = source.seek(0, 2)
    _require(0 < size <= 12 * 1024 * 1024, "PDF превышает допустимый размер.")
    source.seek(max(0, size - 2048))
    xref = re.search(rb"startxref\s+(\d{1,10})\s+%%EOF\s*\Z", source.read())
    _require(xref and int(xref[1]) < size)
    source.seek(int(xref[1]))
    trailer = source.read()
    _require(trailer.startswith(b"xref") and not re.search(rb"/(?:Prev|XRefStm)\b", trailer))
    source.seek(0)
    reader = PdfReader(source, strict=True)
    _require(not reader.is_encrypted, "PDF защищён паролем.")
    _require(0 < reader.trailer["/Size"] <= 10000)
    sizes = _check_streams(reader)
    _require(0 < reader.root_object["/Pages"]["/Count"] <= max_pages and 0 < len(reader.pages) <= max_pages,
             page_limit_error)
    for page in reader.pages:
        content = page.get("/Contents")
        _require(content is not None, "Текст печатной формы в PDF недоступен.")
        content = content.get_object()
        streams = content if isinstance(content, ArrayObject) else [content]
        _require(len(streams) <= 32 and sum(sizes[id(s.get_object())] for s in streams) <= 512 * 1024,
                 "Страница PDF слишком сложна для чтения.")
    return reader


def pdf_layout(page) -> str:
    text = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
    _require(0 < len(text) <= 70000, "Текст печатной формы в PDF недоступен.")
    return text


def parse_supplier_pdf(path: Path, *, page_id: str) -> Draft:
    """Import one complete printed order; scanned or unfamiliar documents require review."""
    try:
        with path.open("rb") as source:
            reader = checked_pdf(source, max_pages=12, page_limit_error="В одном PDF допускается до 12 страниц одного заказа.")
            return _parse_pages([pdf_layout(page) for page in reader.pages], page_id)
    except SupplierPDFError:
        raise
    except Exception as exc:
        raise SupplierPDFError(_FORMAT_ERROR) from exc
