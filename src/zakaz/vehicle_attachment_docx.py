"""Read the printed work and parts tables in vehicle-card Word orders."""

import re
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from zakaz.vehicle_attachments import AttachmentLine, AttachmentParse

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DAY = r"\d{2}[./]\d{2}[./]\d{4}"
_NUMBER = re.compile(r"заказ[\s‐‑–—-]*наряд\s*№\s*(.+?)(?=закрыт\s*:|принят\s*:|\s+от\s+\d|$)", re.I)


def _paragraph(node):
    return "".join(el.text or "" for el in node.iter(_W + "t")).strip()


def _cells(row):
    cells = {}
    start = row.find(_W + "trPr/" + _W + "gridBefore")
    column = int(start.get(_W + "val")) if start is not None else 0
    for cell in row.findall(_W + "tc"):
        text = " ".join(_paragraph(p) for p in cell.findall(_W + "p")).strip()
        if text:
            cells[column] = " ".join(text.split())
        span = cell.find(_W + "tcPr/" + _W + "gridSpan")
        column += int(span.get(_W + "val")) if span is not None else 1
    return cells


def _number(text):
    digits = "".join(text.split()).replace(",", ".")
    if re.fullmatch(r"-?\d+(?:\.\d+)?", digits):
        return Decimal(digits)
    return None


def _read_section(rows, fields, kind):
    code = fields["код работы" if kind == "work" else "номер"]
    qty = fields["крат" if kind == "work" else "количество"]
    cost = fields["стоим." if kind == "work" else "цена"]
    amount_col = fields["сумма"]
    lines, issues, subtotals = [], [], []
    for row in rows:
        values = {value.casefold().strip(":") for value in row.values()}
        if "итого" in values:
            subtotals.append(_number(row.get(amount_col, "")))
            continue
        if not row or values.intersection({"сумма документа", "задолженность", "сумма", "предоплата"}):
            continue
        ordinal = row.get(fields["№"], "").rstrip(".)")
        if not ordinal.isdecimal():
            issues.append("В разделе есть неразобранная строка.")
            continue
        if int(ordinal) != len(lines) + 1:
            issues.append("Нарушена нумерация строк раздела.")
        # The conversion to Word can put the label in an adjacent blank grid cell.
        # The code and the quantity delimit its full printable area.
        name = " ".join(value for pos, value in row.items() if code < pos < qty)
        if not name:
            issues.append("У позиции не прочитано название.")
            continue
        quantity = _number(row.get(qty, ""))
        price = _number(row.get(cost, ""))
        amount = _number(row.get(amount_col, ""))
        unit = next((value for pos, value in row.items() if qty < pos < cost), None) if kind == "material" else None
        if quantity is None or amount is None or price is None or quantity * price != amount:
            issues.append("Не удалось сверить количество, цену и сумму строки.")
        lines.append(AttachmentLine(kind, name, quantity, unit, price, amount, row.get(code)))
    if len(subtotals) != 1 or any(line.amount is None for line in lines) or sum(
        (line.amount for line in lines if line.amount is not None), Decimal(0)
    ) != subtotals[0]:
        issues.append("Не подтверждён печатный итог раздела.")
    return lines, issues


def parse_docx(content: bytes) -> AttachmentParse:
    with ZipFile(BytesIO(content)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.file_size > 48 * 1024 * 1024:
            return AttachmentParse("unreadable", detail="Текст Word-файла слишком велик для локального разбора.")
        xml = archive.read(info)
    body = ElementTree.fromstring(xml).find(_W + "body")
    if body is None:
        return AttachmentParse("unreadable", detail="В Word-файле отсутствует текст документа.")
    paragraphs = [_paragraph(p) for p in body.iter(_W + "p")]
    numbers = {match[1].strip() for p in paragraphs if (match := _NUMBER.search(p))}
    if len(numbers) > 1:
        return AttachmentParse("partial", detail="В одном файле несколько заказ-нарядов.")
    days = re.findall(rf"(?:принят\s*:|заказ[^\n]{{0,80}}?\sот)\s*({_DAY})", "\n".join(paragraphs), re.I)
    day = None
    if len(set(days)) == 1:
        try:
            day = datetime.strptime(days[0].replace("/", "."), "%d.%m.%Y").date()
        except ValueError:
            pass
    lines, issues, totals = [], [], []
    for table in body.iter(_W + "tbl"):
        rows = [_cells(row) for row in table.findall(_W + "tr")]
        for row in rows:
            values = list(row.values())
            if values and values[0].casefold().rstrip(":") == "сумма документа":
                match = re.fullmatch(r"\s*(-?[\d\s]+(?:[,.]\d+)?)\s*(?:руб\.?|₽)?\s*(?:\([^)]*\))?\s*",
                                     " ".join(values[1:]), re.I)
                totals.append(_number(match[1]) if match else None)
        for i, row in enumerate(rows):
            fields = {value.casefold().strip(":"): pos for pos, value in row.items()}
            if not {"№", "сумма", "наименование"} <= fields.keys():
                continue
            if {"код работы", "крат", "стоим."} <= fields.keys():
                kind = "work"
            elif {"номер", "количество", "цена"} <= fields.keys():
                kind = "material"
            else:
                issues.append("Неизвестные колонки в таблице документа.")
                continue
            section, warnings = _read_section(rows[i + 1:], fields, kind)
            lines.extend(section)
            issues.extend(warnings)
            break
    total = totals[0] if len(totals) == 1 else None
    if total is None or any(line.amount is None for line in lines) or sum(
        (line.amount for line in lines if line.amount is not None), Decimal(0)
    ) != total:
        issues.append("Суммы строк и печатный итог документа не сверены.")
    if not lines:
        issues.append("Таблицы работ и материалов Word-файла не распознаны.")
    if not numbers or not day:
        issues.append("Не подтверждены номер или дата заказ-наряда.")
    status = "parsed" if not issues else "partial" if lines or total is not None else "unreadable"
    if any("предварительн" in paragraph.casefold() for paragraph in paragraphs):
        issues.append("Печатная форма: предварительный заказ-наряд.")
    return AttachmentParse(status, tuple(lines), next(iter(numbers), None), day, total,
                           " ".join(dict.fromkeys(issues)) or None)
