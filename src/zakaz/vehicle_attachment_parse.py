"""Read historical vehicle attachments locally, preserving printed amounts and uncertain fields."""

import os
import re
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

import xlrd
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader

from zakaz.ocr import LocalOCR, OCRFailed, OCRUnavailable
from zakaz.one_c_pdf import _HEADING, _MONTHS
from zakaz.parser import parse_order
from zakaz.supplier_pdf import SupplierPDFError, _check_streams, _fields, _rows, parse_supplier_pdf
from zakaz.vehicle_attachments import AttachmentLine, AttachmentParse

# The archive report and native 1C parser may run in different worker threads.
# PDFium requires process-wide serialization, even for different documents.
_PDFIUM_LOCK = Lock()

_MONEY = r"-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d{1,2})?"
_MATERIAL_START = re.compile(r"^\s*(расходные материалы|материалы заказчика|запасные части и материалы)\s*:?\s*$", re.I)
_SECTION_END = re.compile(r"^\s*(?:итого|рекомендации|подписи|всего)", re.I)
_CENTS = r"-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)[,.]\d{2}"
_RECEIPT = re.compile(r"(?:квитанция\s+к|выполненные работы\s+по)\s+заказ[ -]наряду\s*№", re.I)
_APPENDIX_REFERENCE = re.compile(
    r"(?im)^\s*Приложение\s+\d+\s+к\s+заказ[ -]наряду\s*№\s*([^\s№]+)"
    r"\s+от\s+\d{2}\.\d{2}\.\d{4}\s*$")
_WORK_COLUMNS = ["№", "Наименование", "Кол. оп.", "Норма", "н/ч", "Цена н/ч", "Всего", "в т.ч. НДС"]
_PART_COLUMNS = ["№", "Наименование", "Кол-во", "Ед.изм.", "Цена", "Всего", "в т.ч. НДС"]
_DOCUMENT_NUMBERS = re.compile(r"заказ[\s‐‑–—-]*наряду?(?:\s+на\s+ремонт\s+автомобиля)?\s*№\s*([^\s№]+)", re.I)


def _num(value):
    text = " ".join(str(value).split())
    if not re.fullmatch(r"-?\d+(?: \d{3})*(?:[,.]\d+)?", text):
        return None
    try:
        return Decimal(text.replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None


def _supplier(draft):
    rows = [AttachmentLine("work", row.name, row.quantity, price=row.list_price, amount=row.amount)
            for row in draft.works]
    rows.extend(AttachmentLine("material", row.name, row.quantity, row.unit, row.price,
                               row.amount, row.article) for row in draft.materials)
    return AttachmentParse("parsed", tuple(rows), draft.source_number, draft.source_date, draft.total)


def _material_text(line, section):
    # Explicit cells can retain an absent code or amount. In OCR text with
    # spaces, keep uncertain code/name together rather than guessing an article.
    if "|" in line:
        text = line.strip()
        if text.startswith("|") and text.endswith("|"):
            text = text[1:-1]
        cells = [c.strip() for c in text.split("|")]
        if cells and cells[0].isdigit():
            cells = cells[1:]
        if len(cells) == 6 and cells[1]:
            article, name, quantity, unit, price, amount = cells
            return AttachmentLine("material", name, _num(quantity), unit or None, _num(price), _num(amount),
                                  article or None, section)
    match = re.fullmatch(rf"\s*\d+[.)]?\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s+([А-Яа-яЁёA-Za-z.]+)"
                         rf"\s+({_MONEY})\s+({_MONEY})\s*", line)
    if match:
        name, quantity, unit, price, amount = match.groups()
        return AttachmentLine("material", name, _num(quantity), unit, _num(price), _num(amount), section=section)
    return None


def _paper(text, *, ocr=False):
    if _RECEIPT.search(text):
        return _receipt(text, ocr=ocr)
    draft = parse_order(text)
    lines = [AttachmentLine("work", row.name, row.quantity, price=row.price, amount=row.amount) for row in draft.works]
    issues = []
    section = None
    for raw in text.splitlines():
        start = _MATERIAL_START.match(raw)
        if start:
            section = start[1]
        elif section and _SECTION_END.match(raw):
            section = None
        elif section and raw.strip() and not re.search(r"наименование|^\s*(?:№|код)\b", raw, re.I):
            row = _material_text(raw, section)
            if row:
                lines.append(row)
            else:
                issues.append("В таблице материалов есть неразобранная строка.")
    if not lines:
        issues.append("Таблицы работ и материалов не распознаны.")
    if any(row.amount is None or row.quantity is None or row.price is None for row in lines):
        issues.append("Некоторые строки распознаны без количества, цены или суммы.")
    if draft.total is None:
        issues.append("Печатный итог не найден.")
    elif sum((row.amount for row in lines if row.amount is not None), Decimal(0)) != draft.total:
        issues.append("Сумма прочитанных строк отличается от итога.")
    # Zero-price rows would be invisible in a grand-total comparison. The
    # supported Splus print form also gives quantity and amount per table.
    for kind, label in (("work", "работ"), ("material", "материалов")):
        subtotal = re.findall(rf"(?im)^\s*Итого {label}:\s*(\d+(?:[.,]\d+)?)\s+на сумму:\s*({_MONEY})\s*$", text)
        section_rows = [line for line in lines if line.kind == kind]
        if (len(subtotal) != 1
                or sum((r.quantity or 0 for r in section_rows), Decimal(0)) != _num(subtotal[0][0])
                or sum((r.amount or 0 for r in section_rows), Decimal(0)) != _num(subtotal[0][1])):
            issues.append(f"Полнота раздела «Итого {label}» не подтверждена.")
    if ocr:
        issues.append("Результат локального OCR требует сверки с оригиналом.")
    status = "parsed" if not issues else "partial" if lines or draft.total is not None else "unreadable"
    result = AttachmentParse(status, tuple(lines), draft.source_number, draft.source_date, draft.total,
                             " ".join(dict.fromkeys(issues)) or None)
    return _verify_single_document(text, result)


def _verify_single_document(text, parsed):
    if len({n.casefold() for n in _DOCUMENT_NUMBERS.findall(text)}) > 1:
        return replace(parsed, status="partial" if parsed.lines else "unreadable",
                       order_number=None, order_date=None, total=None,
                       detail="В одном вложении несколько номеров заказ-нарядов. Требуется раздельная сверка.")
    return parsed


def _identity(heading):
    match = _HEADING.search(heading)
    if not match:
        return None, None
    text = " ".join(match[2].split()).lower()
    try:
        if "." in text:
            day = datetime.strptime(text, "%d.%m.%Y").date()
        else:
            d, m, y = text.split()
            day = datetime(int(y), _MONTHS.index(m) + 1, int(d)).date()
    except (ValueError, OverflowError):
        day = None
    return match[1], day


RECOVERED_RECEIPT = "Печатная форма: проверена квитанция без работ или с бесплатной работой."


def _parts_only_receipt(text, rows, identities):
    """A matching issue invoice can be the sole section of a receipt."""
    invoices = re.findall(r"(?im)^\s*Расходная накладная к заказ[ -]наряду\s*№\s*([^\s№]+)"
                          r"\s+от\s+(\d{2}\.\d{2}\.\d{4})\s*$", text)
    if len(invoices) != 1 or identities != {invoices[0]}:
        return False
    if re.search(r"(?i)выполненные\s+работы|итого\s+работ|кол\.\s*оп\.|н/ч", text):
        return False
    headers = [row for row in rows if row[0] == "№"]
    return headers == [_PART_COLUMNS]


def _printed_zero_work(text, cells, columns):
    # This form leaves the hourly rate blank on a no-charge work line. Verify
    # both printed zeros against the text layer as well as the table borders.
    if (columns != {s.lower(): i for i, s in enumerate(_WORK_COLUMNS)}
            or cells[4:] != ["Рубль", "", "0,00", "0,00"]):
        return False
    printed = " ".join(filter(None, cells))
    return sum(" ".join(line.split()) == printed for line in text.splitlines()) == 1


def _receipt(text, rows=(), *, ocr=False):
    """Supplier receipt with separate operation count, time norm, amount and VAT."""
    identities = set(re.findall(r"(?i)(?:выполненные работы по|квитанция к)\s+заказ[ -]наряду\s*№\s*([^\s№]+)"
                                r"\s+от\s+(\d{2}\.\d{2}\.\d{4})\b", text))
    identity = _identity("Заказ-наряд № %s от %s" % next(iter(identities))) if len(identities) == 1 else (None, None)
    totals = re.findall(rf"(?im)^\s*Итого\s+по\s+заказ[ -]наряду\s*:\s*({_CENTS})(?=\s|$)", text)
    total = _num(totals[0]) if len(totals) == 1 else None
    if not rows:
        rows = []
        # Image OCR has no cell boundaries. Retain only complete rows with this
        # form's currency column and all three separated monetary values.
        work = re.compile(rf"^\s*(\d+)\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s+(\d+[.,]\d{{3}})"
                          rf"\s+(рубль|руб\.?)\s+({_CENTS})\s+({_CENTS})\s+({_CENTS})\s*$", re.I)
        if re.search(r"Кол\.\s*оп\.\s+Норма\s+н/ч", text, re.I):
            rows.append(_WORK_COLUMNS)
            rows.extend(list(match.groups()) for line in text.splitlines() if (match := work.fullmatch(line)))
        # Unlike works, the material tables in this receipt use a unit of
        # measure, no time norm and (in this layout) no article column.
        part = re.compile(rf"^\s*(\d+)\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s+([а-яёa-z./³²-]+)"
                          rf"\s+({_CENTS})\s+({_CENTS})\s+({_CENTS})\s*$", re.I)
        section = re.search(r"(?ims)^\s*(?:расходные материалы|запасные части и материалы)\s*:?\s*$"
                            r"(.*?)^\s*итого материалов", text)
        if section and re.search(r"Наименование\s+Кол-во\s+Ед\.\s*изм\.\s+Цена", section[1], re.I):
            rows.append(_PART_COLUMNS)
            rows.extend(list(match.groups()) for line in section[1].splitlines() if (match := part.fullmatch(line)))
    issues = []
    lines = []
    columns = {}
    kind = None
    counts = {"work": 0, "material": 0}
    recovered = False
    for cells in rows:
        if cells[0] == "№" and "Наименование" in cells:
            columns = {s.lower(): i for i, s in enumerate(cells) if s}
            kind = "work" if "кол. оп." in columns else "material" if {"цена", "всего"} <= columns.keys() else None
            continue
        if not kind or not cells[0].isdigit() or "на сумму:" in cells or all(s.isdigit() for s in cells):
            continue
        def value(*names):
            matching = [cells[columns[n]] for n in names if n in columns and columns[n] < len(cells)]
            return matching[0] if len(matching) == 1 else None
        if len(cells) != max(columns.values()) + 1:
            issues.append("Есть строка с неоднозначными колонками.")
            continue
        counts[kind] += 1
        name = value("наименование")
        if not name or counts[kind] != int(cells[0]):
            issues.append("Нарушены имена или нумерация строк.")
        if not name:
            continue
        qty = _num(value("кол. оп.", "кол-во", "количество", "кол."))
        amount = _num(value("всего"))
        price = _num(value("цена н/ч", "цена"))
        norm = _num(value("норма")) if kind == "work" else Decimal(1)
        zero_work = (kind == "work" and not ocr and price is None and qty is not None and qty > 0
                     and norm is not None and norm > 0 and _printed_zero_work(text, cells, columns))
        recovered |= zero_work
        if not zero_work and (qty is None or amount is None or price is None or norm is None
                              or abs(qty * norm * price - amount) > Decimal(".01")):
            issues.append("Не удалось сверить количество, цену и сумму строки.")
        lines.append(AttachmentLine(kind, name, qty, value("ед.изм.", "ед. изм."), price if norm == 1 else None,
                                    amount, value("код", "артикул")))
    for kind, label in (("work", "работ"), ("material", "материалов")):
        subset = [row for row in lines if row.kind == kind]
        if kind == "work" and not subset and lines and not ocr and _parts_only_receipt(text, rows, identities):
            recovered = True
            continue
        if kind == "material" and not subset and not re.search(r"(?im)^\s*(?:расходные материалы|итого материалов)", text):
            continue
        subtotals = re.findall(rf"(?im)^\s*Итого {label}:\s*(\d+(?:[.,]\d+)?)\s+на сумму:\s*({_CENTS})(?=\s|$)", text)
        if (len(subtotals) != 1 or sum((r.quantity or 0 for r in subset), Decimal(0)) != _num(subtotals[0][0])
                or sum((r.amount or 0 for r in subset), Decimal(0)) != _num(subtotals[0][1])):
            issues.append(f"Не подтверждён итог раздела «{label}».")
    if not identity[0] or not identity[1] or total is None or sum((r.amount or 0 for r in lines), Decimal(0)) != total:
        issues.append("Не удалось сверить номер, дату и общий итог документа.")
    if ocr:
        issues.append("Результат локального OCR требует сверки с оригиналом.")
    status = "parsed" if lines and not issues else "partial" if lines or total is not None else "unreadable"
    parsed = AttachmentParse(status, tuple(lines), *identity, total, " ".join(dict.fromkeys(issues)) or None)
    # A receipt and its work table can agree while its appendix refers to a
    # different order. Preserve both printed references and the single total.
    parsed = _verify_single_document(_APPENDIX_REFERENCE.sub("", text), parsed)
    if parsed.order_number:
        references = sorted({number for number in _APPENDIX_REFERENCE.findall(text)
                             if number.casefold() != parsed.order_number.casefold()})
        if references:
            detail = (f"Заказ в квитанции и работах: № {parsed.order_number}. "
                      f"В приложении указан другой номер: {', '.join(references)}.")
            parsed = replace(parsed, status="partial", detail=" ".join(filter(None, [parsed.detail, detail])))
    if recovered and parsed.status == "parsed":
        parsed = replace(parsed, detail=RECOVERED_RECEIPT)
    if "предварительн" in text.casefold():
        return replace(parsed, detail=((parsed.detail or "") + " Предварительный заказ-наряд.").strip())
    return parsed


def _native_xls(data):
    """Use the named native 1C columns, including the unpriced customer-supplied section."""
    book = xlrd.open_workbook(file_contents=data, on_demand=True)
    try:
        if book.nsheets != 1:
            return AttachmentParse("unreadable", detail="Книга содержит несколько листов, нужна сверка документов.")
        sheet = book.sheet_by_index(0)
        if not sheet.nrows or not sheet.ncols or sheet.nrows * sheet.ncols > 500_000:
            return AttachmentParse("unreadable", detail="Размер таблицы не позволяет прочитать заказ.")
        rows = [[" ".join(str(v).split()) for v in sheet.row_values(i)] for i in range(sheet.nrows)]
    finally:
        book.release_resources()
    return _native_table(rows, _identity(" ".join(rows[0])))


def _native_table(rows, identity):
    number, day = identity
    lines = []
    issues = []
    section = kind = None
    columns = {}
    total = None
    sections = set()
    counts = defaultdict(int)
    for cells in rows:
        first = cells[0].strip().lower()
        if first.startswith(("перечень выполняемых работ", "используемые запасные части")):
            kind = "work" if first.startswith("перечень") else "material"
            section, columns = cells[0], {}
        elif first == "стоимость":
            section = None
            columns = {v.lower(): idx for idx, v in enumerate(cells) if v}
        elif first == "итого" and not section and columns.get("общая сумма", len(cells)) < len(cells):
            total = _num(cells[columns["общая сумма"]])
        elif section and first.startswith("№"):
            columns = {v.lower(): idx for idx, v in enumerate(cells) if v}
            sections.add(section)
        elif section and re.fullmatch(r"\d+(?:\.0+|\.)?", first) and columns:
            counts[section] += 1
            if _num(first.rstrip(".")) != counts[section]:
                issues.append("Нарушена нумерация строк раздела.")
            def field(*prefixes):
                hits = [i for header, i in columns.items() if any(header == p or header.startswith(p + " ") for p in prefixes)]
                return cells[hits[0]] if len(hits) == 1 and hits[0] < len(cells) else ""

            name = field("наименование работы", "наименование запчасти")
            if not name:
                issues.append("У строки отсутствует название.")
                continue
            amount = _num(cells[columns["сумма"]]) if columns.get("сумма", len(cells)) < len(cells) else None
            qtykey = "кол" if kind == "work" else "кол-во"
            qty = _num(cells[columns[qtykey]]) if columns.get(qtykey, len(cells)) < len(cells) else None
            price = _num(cells[columns["цена"]]) if columns.get("цена", len(cells)) < len(cells) else None
            # Цена н/ч is not necessarily the price per repair operation.
            if kind == "work" and any("нормо" in header and idx < len(cells) and _num(cells[idx]) == 1
                                      for header, idx in columns.items()):
                price = _num(field("цена н/ч"))
            lines.append(AttachmentLine(kind, name, qty, field("ед. изм.") or None, price, amount,
                                        field("артикул") or None, section))
            if qty is None or (amount is None and "принятые от заказчика" not in section.lower()):
                issues.append("В строке отсутствует количество или стоимость.")
        elif section and any(cells) and not first.startswith(("итого", "№")):
            issues.append("В таблице есть неразобранная строка.")
    if not number or not day or len(sections) != 3:
        issues.append("Не подтверждены заголовок и все разделы печатной формы.")
    if total is None or total != sum((r.amount or 0 for r in lines), Decimal(0)):
        issues.append("Печатный итог и суммы строк не удалось сверить.")
    status = "parsed" if lines and not issues else "partial" if lines or total is not None else "unreadable"
    return AttachmentParse(status, tuple(lines), number, day, total, " ".join(dict.fromkeys(issues)) or None)


def _native_pdf_rows(page, textpage):
    """Recover cells from the native print form's own row and column borders."""
    borders = defaultdict(set)
    rows = []
    for obj in page.get_objects(textpage=textpage, max_depth=1):
        left, bottom, right, top = obj.get_bounds()
        if obj.type == 2 and 0 < right - left <= 3 and top - bottom > 4:
            borders[round(bottom, 1), round(top, 1)].add(round((left + right) / 2, 1))
        elif obj.type == 1:
            label = " ".join(obj.extract().split())
            if label.lower().startswith(("перечень выполняемых работ", "используемые запасные части")):
                rows.append(((bottom + top) / 2, [label]))
    for (bottom, top), edges in borders.items():
        if not 2 <= len(edges) <= 32:
            continue
        edges = sorted(edges)
        cells = [" ".join(textpage.get_text_bounded(left + .5, bottom + 1, right - .5, top - 1).split())
                 for left, right in zip(edges, edges[1:])]
        if len(cells) > 1 and any(cells):
            rows.append(((bottom + top) / 2, cells))
    return [cells for _, cells in sorted(rows, reverse=True)]


RECOVERED_WORK_GRID = "Печатная форма: работы восстановлены по сетке PDF."
_GRID_HEADER = ["Код работы", "Наименование", "Крат", "Коэф", "Цена н/ч", "Время", "Стоим.", "Сумма"]


def _recover_work_grid(doc, text, plain):
    """A one-page vendor print whose text operators put the section title after the table."""
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    title = "Выполненные работы"
    if (lines.count(title) != 1 or len(_DOCUMENT_NUMBERS.findall(text)) != 1
            or re.findall(r"Страниц[аa] (\d+ / \d+)", "\n".join(lines)) != ["1 / 1"]
            or any(_MATERIAL_START.fullmatch(line) for line in lines)):
        return None
    headings = [line for line in lines if re.fullmatch(r"(?:Предварительный )?Заказ-наряд № ЗН-\d+", line, re.I)]
    dates = [line for line in lines if re.fullmatch(r"Дата при[её]ма заказа: \d\d\.\d\d\.\d{4} \d\d:\d\d", line, re.I)]
    if (len(headings) != 1 or len(dates) != 1
            or len(re.findall(r"(?:Принят|Дата при[её]ма заказа):", text, re.I)) != 1
            or text.casefold().count("предварительн") != headings[0].casefold().count("предварительн")):
        return None
    page = doc[0]
    try:
        textpage = page.get_textpage()
        try:
            grid = _native_pdf_rows(page, textpage)
        finally:
            textpage.close()
    finally:
        page.close()
    end = lines.index(title)
    start = end - len(grid)
    if (len(grid) < 3 or grid[0] != _GRID_HEADER or grid[-1][:-1] != ["Итого:", "", ""]
            or start < 2 or headings[0] not in lines[:start] or dates[0] not in lines[:start]
            or end + 2 >= len(lines)):
        return None
    # Reject dropped rows, fragments and unexpected cells, even if they cost zero.
    if [" ".join(" ".join(row).split()) for row in grid] != lines[start:end]:
        return None
    for row in grid[1:-1]:
        if (len(row) != 8 or row[0] or not row[1] or row[4] or row[5]
                or not all(row[i] for i in (2, 3, 6, 7))):
            return None
    # pypdf's layout mode can merge adjacent cells and even adjacent lines.
    # Plain text must still corroborate the full number and uninterrupted table.
    other = [" ".join(line.split()) for line in plain.splitlines() if line.strip()]
    if (headings[0] not in other or _DOCUMENT_NUMBERS.findall(plain) != _DOCUMENT_NUMBERS.findall(text)
            or other.count(lines[start]) != 1):
        return None
    header = other.index(lines[start])
    if other[header:header + len(grid) + 3] != lines[start:end + 3]:
        return None
    work = re.fullmatch(rf"Стоимость работ: ({_CENTS})", lines[end + 1], re.I)
    due = re.fullmatch(rf"К оплате: ({_CENTS}) \(Без НДС\)", lines[end + 2], re.I)
    if (not work or not due or not re.fullmatch(_CENTS, grid[-1][-1])
            or not _num(work[1]) == _num(due[1]) == _num(grid[-1][-1])
            or len(re.findall(r"(?i)Итого:|Стоимость работ:|К оплате:|Сумма документа:", text)) != 3):
        return None
    # Restore only layout; the normal vendor parser still verifies each price,
    # quantity, coefficient, subtotal, grand total, date and preliminary flag.
    table = ["  ".join(value for value in row if value) for row in grid]
    parsed = _vendor_layout("\n".join([*lines[:start], title, *table, *lines[end + 1:]]))
    if parsed is None or parsed.status != "parsed" or len(parsed.lines) != len(grid) - 2:
        return None
    return replace(parsed, detail=f"{RECOVERED_WORK_GRID} {parsed.detail or ''}".strip())


def _vendor_print(data, doc, texts):
    """Printed ЗН forms: empty time/rate cells, optional discounts, articles wrapping over lines."""
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted or len(reader.pages) > 40:
        return None
    _check_streams(reader)
    pages = [page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False) for page in reader.pages]
    parsed = _vendor_layout("\n".join(pages))
    if parsed is None and len(pages) == len(doc) == len(texts) == 1:
        return _recover_work_grid(doc, texts[0], reader.pages[0].extract_text())
    return parsed


def _vendor_materials(section):
    # Older forms omit the row-number column. Give the shared, strict table
    # reader logical row numbers while preserving all printed cells and wraps.
    if _fields(section[0]) == ["Номер", "Наименование", "Количество", "Цена", "Сумма"]:
        numbered = ["   №  " + section[0]]
        count = 0
        for line in section[1:-1]:
            fields = _fields(line)
            if len(fields) in (5, 6) and _num(fields[-1]) is not None:
                count += 1
                numbered.append(f"{count:>4}  " + line)
            else:
                numbered.append("      " + line)
        section = [*numbered, section[-1]]
    return _rows(section, materials=True, page_id="attachment")


def _vendor_layout(text):
    text = text.replace("\u00a0", " ").replace("\u202f", " ")
    if not re.search(r"(?im)^\s*Выполненные работы\s*$", text):
        return None
    lines = [line for line in text.splitlines() if line.strip() and not re.fullmatch(r"Страниц[аa]\s+\d+\s*/\s*\d+", line.strip())]
    labels = [line.strip() for line in lines]
    work_start = labels.index("Выполненные работы")
    result = []
    issues = []
    try:
        header = _fields(lines[work_start + 1])
        if not {"Код работы", "Наименование", "Крат", "Стоим.", "Сумма"} <= set(header):
            return None
        numbered, discount, coef = "№" in header, "Скидка" in header, "Коэф" in header
        if discount:
            heading = lines[work_start + 1]
            discount_boundary = (heading.index("Стоим.") + heading.index("Скидка")) / 2
            amount_boundary = (heading.index("Скидка") + heading.index("Сумма")) / 2
        end = next(i for i in range(work_start + 2, len(lines)) if labels[i].startswith("Итого:"))
        total_discount = Decimal(0)
        previous_name_position = None
        for line in lines[work_start + 2:end]:
            cells = _fields(line)
            if cells == header:
                continue
            position = len(line) - len(line.lstrip())
            if (len(cells) == 1 and previous_name_position is not None and abs(position - previous_name_position) <= 1
                    and any(char.isalpha() for char in cells[0])):
                result[-1] = replace(result[-1], name=f"{result[-1].name} {cells[0]}")
                continue
            previous_name_position = None
            if discount:
                positions = [m.start() for m in re.finditer(r"\S+(?: \S+)*", line)]
                if len(positions) >= 2 and positions[-2] < discount_boundary and positions[-1] >= amount_boundary:
                    # No discount was printed between the listed price and
                    # amount. Both row arithmetic and the discount subtotal
                    # below must still match before accepting this layout.
                    cells.insert(-1, "0")
            if numbered:
                if cells[0] != str(len(result) + 1):
                    issues.append("В таблице работ есть строка без подтверждённого номера.")
                    continue
                cells = cells[1:]
            numeric_tail = 3 + int(discount) + int(coef)
            if len(cells) not in (numeric_tail + 1, numeric_tail + 2):
                issues.append("В таблице работ не подтверждены колонки.")
                continue
            name = cells[-numeric_tail - 1]
            article = cells[0] if len(cells) == numeric_tail + 2 else None
            qty = _num(cells[-numeric_tail])
            coefficient = _num(cells[-numeric_tail + 1]) if coef else Decimal(1)
            listed = _num(cells[-3] if discount else cells[-2])
            reduction = _num(cells[-2]) if discount else Decimal(0)
            amount = _num(cells[-1])
            if not name or _num(name) is not None:
                issues.append("Не удалось прочитать название работы.")
                continue
            if (None in (qty, coefficient, listed, reduction, amount)
                    or abs(qty * listed * coefficient - reduction - amount) > Decimal(".01")):
                issues.append("Цена, количество, скидка и сумма работы не согласованы.")
            total_discount += reduction or 0
            result.append(AttachmentLine("work", name, qty, price=listed, amount=amount, article=article))
            previous_name_position = line.index(name)
        sums = _fields(lines[end])
        if (sum((row.amount or 0 for row in result), Decimal(0)) != _num(sums[-1])
                or (discount and total_discount != _num(sums[-2]))):
            issues.append("Не подтверждён подытог работ.")
        if "Запасные части и материалы" in labels:
            parts = labels.index("Запасные части и материалы") + 1
            stop = next(i for i in range(parts + 1, len(lines)) if labels[i].startswith("Итого:"))
            for row in _vendor_materials(lines[parts:stop + 1]):
                result.append(AttachmentLine("material", row.name, row.quantity, row.unit, row.price, row.amount,
                                             row.article, "Запасные части и материалы"))
    except (SupplierPDFError, StopIteration, IndexError):
        issues.append("Не удалось подтвердить все строки и подытоги таблиц.")
    number = re.search(r"(?im)^\s*(?:(Предварительный)\s+)?Заказ-наряд\s*№\s*([^\s№]+)", text)
    date = re.search(r"(?i)(?:Принят|Дата при[её]ма заказа):\s*(\d\d\.\d\d\.\d{4})", text)
    identity = _identity(f"Заказ-наряд № {number[2]} от {date[1]}") if number and date else (None, None)
    amounts = set(re.findall(rf"(?i)(?:Сумма документа|К оплате):\s*({_CENTS})", text))
    total = _num(next(iter(amounts))) if len(amounts) == 1 else None
    if not identity[0] or not identity[1] or not result or total != sum((r.amount or 0 for r in result), Decimal(0)):
        issues.append("Не удалось сверить номер, дату и итог печатного заказа.")
    status = "parsed" if result and not issues else "partial" if result or total is not None else "unreadable"
    if number and number[1]:
        issues.append("Печатная форма: предварительный заказ-наряд.")
    parsed = AttachmentParse(status, tuple(result), *identity, total, " ".join(dict.fromkeys(issues)) or None)
    return _verify_single_document(text, parsed)


def _ocr_page(image, folder):
    if image.width * image.height > 40_000_000:
        raise OCRFailed("Изображение превышает ограничение 40 мегапикселей")
    try:
        import tesserocr
    except ImportError:
        raster = folder / "page.png"
        ImageOps.exif_transpose(image).save(raster)
        return LocalOCR().recognize(raster).text

    gray = ImageOps.autocontrast(ImageOps.exif_transpose(image).convert("L"))
    scale = min(2, 3200 / max(gray.size))
    if max(gray.size) < 1500 or scale < 1:
        gray = gray.resize(tuple(max(1, round(n * scale)) for n in gray.size), Image.Resampling.LANCZOS)
    options = {"path": os.environ["TESSDATA_PREFIX"]} if os.environ.get("TESSDATA_PREFIX") else {}
    try:
        engine = tesserocr.PyTessBaseAPI(lang="rus+eng", psm=tesserocr.PSM.SINGLE_BLOCK, **options)
    except RuntimeError as exc:
        raise OCRUnavailable("Локальному Tesseract недоступны языковые модели rus и eng.") from exc
    with engine:
        engine.SetImage(gray)
        engine.SetSourceResolution(300)
        if not engine.Recognize(timeout=60_000):
            raise OCRFailed("Локальный OCR не завершил чтение страницы.")
        text = engine.GetUTF8Text()
    if not text.strip():
        raise OCRFailed("Текст на странице не распознан.")
    return text


def _ocr_result(texts, missing, *, used_ocr=True):
    parsed = _paper("\n".join(texts), ocr=used_ocr)
    if missing:
        skipped = ", ".join(str(i) for i, _ in missing)
        errors = " ".join(dict.fromkeys(str(error) for _, error in missing))
        parsed = replace(parsed, detail=f"Не прочитаны страницы: {skipped}. {errors} {parsed.detail or ''}".strip())
    return parsed


def _pdf(data, path, *, allow_ocr=True):
    # The contractor-specific parser validates every quantity and subtotal.
    try:
        return _supplier(parse_supplier_pdf(path, page_id="attachment"))
    except SupplierPDFError:
        pass
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK, pdfium.PdfDocument(data) as doc:
        if not 1 <= len(doc) <= 40:
            return AttachmentParse("unreadable", detail="Не удалось разобрать все страницы PDF.")
        texts = []
        used_ocr = False
        native_rows = []
        identity = (None, None)
        receipt = False
        missing_pages = []
        for index in range(len(doc)):
            page = doc[index]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_bounded()
                    if index == 0 and "перечень выполняемых работ" in text.lower():
                        identity = _identity(text)
                    receipt = receipt or bool(_RECEIPT.search(text))
                    if identity[0] or receipt:
                        native_rows.extend(_native_pdf_rows(page, textpage))
                finally:
                    textpage.close()
                width, height = page.get_size()
                # Scanner watermarks/page counters can form a tiny text layer on
                # top of a full-page scanned order. They cannot replace its OCR.
                has_scan = len(text.strip()) < 100 and any(
                    (right - left) * (top - bottom) > width * height * .4
                    for obj in page.get_objects(filter=[3], max_depth=1)
                    for left, bottom, right, top in [obj.get_bounds()])
                if not text.strip() or has_scan:
                    if not allow_ocr:
                        return AttachmentParse("unreadable", detail="Для проверки PDF требуется OCR.")
                    scale = min(3, 3000 / max(width, height))
                    bitmap = page.render(scale=scale)
                    try:
                        try:
                            text = _ocr_page(bitmap.to_pil(), path.parent)
                        except (OCRFailed, OCRUnavailable) as exc:
                            text = ""
                            missing_pages.append((index + 1, exc))
                    finally:
                        bitmap.close()
                    used_ocr = True
                texts.append(text)
            finally:
                page.close()
        if identity[0] and native_rows:
            parsed = _native_table(native_rows, identity)
            if used_ocr:
                detail = "В печатной форме есть страницы со сканами. Нужна сверка прочитанных строк."
                parsed = replace(parsed, status="partial" if parsed.lines or parsed.total is not None else "unreadable",
                                 detail=detail + " " + (parsed.detail or ""))
            return _verify_single_document("\n".join(texts), parsed)
        if receipt and native_rows and not used_ocr:
            return _receipt("\n".join(texts), native_rows)
        if any(re.search(r"(?im)^\s*Выполненные работы\s*$", text) for text in texts) and not used_ocr:
            try:
                vendor = _vendor_print(data, doc, texts)
            except SupplierPDFError:
                vendor = None
            if vendor is not None:
                return vendor
    return _ocr_result(texts, missing_pages, used_ocr=used_ocr)


def parse_attachment(filename: str, content: bytes, *, allow_ocr: bool = True) -> AttachmentParse:
    """Read the supplied original without networking, creating drafts, or issuing 1C operations."""
    if not content or len(content) > 64 * 1024 * 1024:
        return AttachmentParse("unreadable", detail="Файл пуст или превышает размер локального разбора.")
    suffix = Path(filename).suffix.lower()
    try:
        if content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            return _native_xls(content)
        if suffix == ".docx" and content.startswith(b"PK"):
            from zakaz.vehicle_attachment_docx import parse_docx

            return parse_docx(content)
        if suffix in {".txt", ".tsv"} and not content.startswith(b"%PDF-"):
            encodings = ("utf-16",) if content.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "cp1251")
            for enc in encodings:
                try:
                    return _paper(content.decode(enc))
                except UnicodeDecodeError:
                    continue
            return AttachmentParse("unreadable", detail="Не удалось определить кодировку текста.")
        with TemporaryDirectory(prefix="zakaz-attachment-") as folder:
            path = Path(folder) / "source"
            path.write_bytes(content)
            if content.startswith(b"%PDF-"):
                return _pdf(content, path, allow_ocr=allow_ocr)
            if not allow_ocr:
                return AttachmentParse("unreadable", detail="Для проверки изображения требуется OCR.")
            with Image.open(BytesIO(content)) as image:
                pages = getattr(image, "n_frames", 1)
                if pages > 40:
                    return AttachmentParse("unreadable", detail="Изображение превышает 40 страниц.")
                texts, missing = [], []
                for index in range(pages):
                    image.seek(index)
                    try:
                        texts.append(_ocr_page(image, path.parent))
                    except (OCRFailed, OCRUnavailable) as exc:
                        missing.append((index + 1, exc))
            return _ocr_result(texts, missing)
    except (OCRFailed, OCRUnavailable) as exc:
        return AttachmentParse("unreadable", detail=str(exc))
    except UnidentifiedImageError:
        return AttachmentParse("unreadable", detail="Формат вложения не поддерживается или файл повреждён.")
    except Exception as exc:
        # Malformed or unknown files stay available verbatim. Avoid leaking private
        # filenames, PDF passwords or document text through parser diagnostics.
        return AttachmentParse("unreadable", detail=f"Формат не распознан или файл повреждён ({type(exc).__name__}).")
