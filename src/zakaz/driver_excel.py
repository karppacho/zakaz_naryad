"""Verify the XLSX from «Список водителей → Ещё → Сохранить в Excel»."""

import csv
import logging
import re
from collections import Counter
from collections.abc import Generator, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from io import BytesIO, StringIO
from itertools import islice
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring, iterparse
from openpyxl import load_workbook
from openpyxl.cell.read_only import ReadOnlyCell
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.cell_range import CellRange
from openpyxl.xml.constants import SHEET_MAIN_NS, WORKSHEET_TYPE, XLSX

from .contract_check_source import ContractSourceError, _clean
from .contract_drivers import (
    _DEBT,
    _GROUP,
    _NAMES,
    _TERMS,
    DriverExport,
    _header,
    _index,
    verify_driver_export,
)

_MAX_FILE_BYTES = 16 * 1024 * 1024
# Large 1C worksheets are highly repetitive XML. Stream those cells, but
# keep the original tighter budget for shared strings, styles and other parts.
_MAX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_METADATA_BYTES = 64 * 1024 * 1024
_MAX_MEMBERS = 512
_MAX_COLUMNS = 256
_MAX_ROWS = 100_000
_MANIFEST = "[Content_Types].xml"
_XML = f"{{{SHEET_MAIN_NS}}}"
_DRIVERS = "Водители"
_TITLES = {"список водителей", "водители"}
_GROUPED_CODE = re.compile(r"[0-9]{1,3}(?: [0-9]{3})+")
_Row = tuple[ReadOnlyCell, ...]
_SheetRow = tuple[int, _Row, list[CellRange]]
logger = logging.getLogger(__name__)


def _check_container(data: bytes, *, subject: str = _DRIVERS) -> None:
    if not data:
        raise ContractSourceError(f"{subject}: файл XLSX пуст.")
    if len(data) > _MAX_FILE_BYTES:
        raise ContractSourceError(f"{subject}: файл XLSX превышает допустимый размер.")
    if data.startswith(b"PK"):
        return
    format_error = f"{subject}: вместо XLSX получен "
    if data.startswith(bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1")):
        raise ContractSourceError(format_error + "контейнер XLS/OLE.")
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    prefix = data[:256].decode(encoding, errors="replace").lstrip().lower()
    if prefix.startswith(("<!doctype html", "<html", "<table")):
        raise ContractSourceError(format_error + "документ HTML.")
    if prefix.startswith("<"):
        raise ContractSourceError(format_error + "документ XML.")
    raise ContractSourceError(f"{subject}: неизвестный формат файла, ожидался XLSX.")


def _sheet_parts(archive: ZipFile, *, subject: str) -> set[str]:
    members = archive.infolist()
    if len(members) > _MAX_MEMBERS:
        raise ContractSourceError(f"{subject}: слишком много частей в XLSX ({len(members)}).")
    if len({item.filename for item in members}) != len(members):
        raise ContractSourceError(f"{subject}: повторяющиеся имена частей XLSX.")
    expanded = sum(item.file_size for item in members)
    if subject == _DRIVERS:
        logger.info("Contract pilot drivers XLSX: parts=%d expanded_bytes=%d", len(members), expanded)
    if expanded > _MAX_EXPANDED_BYTES:
        raise ContractSourceError(f"{subject}: превышен размер XLSX в распакованном виде ({expanded} байт).")
    if _MANIFEST not in archive.namelist():
        raise ContractSourceError(f"{subject}: получен ZIP-архив, не XLSX.")
    if archive.getinfo(_MANIFEST).file_size > _MAX_METADATA_BYTES:
        raise ContractSourceError(f"{subject}: превышен размер описания книги XLSX.")
    manifest = fromstring(archive.read(_MANIFEST), forbid_dtd=True)
    if sum(part.get("ContentType") == XLSX for part in manifest) != 1:
        raise ContractSourceError(f"{subject}: в ZIP не подтверждён формат книги XLSX.")
    sheets = {
        part.attrib["PartName"].lstrip("/")
        for part in manifest if part.get("ContentType") == WORKSHEET_TYPE
    }
    if sum(item.file_size for item in members if item.filename not in sheets) > _MAX_METADATA_BYTES:
        raise ContractSourceError(f"{subject}: превышен размер служебных данных книги XLSX.")
    return sheets


def _sheet_layout(archive: ZipFile, path: str, *, subject: str) -> list[CellRange]:
    merges = []
    row_number = column = 0
    # Validate actual coordinates: a cached sheet range, duplicate coordinates
    # or out-of-order rows must not cause openpyxl to omit data.
    with archive.open(path) as source:
        for event, node in iterparse(source, events=("start", "end"), forbid_dtd=True):
            if event == "end":
                node.clear()
            elif node.tag == _XML + "row":
                position = int(node.get("r", row_number + 1))
                if not row_number < position <= _MAX_ROWS:
                    raise ContractSourceError(f"{subject}: нарушены координаты или размер строк XLSX.")
                row_number, column = position, 0
            elif node.tag == _XML + "c":
                ref = node.get("r")
                cell_row, cell_column = coordinate_to_tuple(ref) if ref else (row_number, column + 1)
                if cell_row != row_number or not column < cell_column <= _MAX_COLUMNS:
                    raise ContractSourceError(f"{subject}: нарушены координаты или размер столбцов XLSX.")
                column = cell_column
            elif node.tag == _XML + "f":
                raise ContractSourceError(f"{subject}: в таблице XLSX обнаружены формулы.")
            elif node.tag == _XML + "mergeCell":
                region = CellRange(node.attrib["ref"])
                if region.max_col > _MAX_COLUMNS or region.max_row > _MAX_ROWS:
                    raise ContractSourceError(f"{subject}: объединение выходит за допустимые границы XLSX.")
                merges.append(region)
    return merges


def _read_book(data: bytes, *, subject: str = _DRIVERS) -> Generator[_SheetRow, None, None]:
    """Stream checked rows; a second populated sheet invalidates the whole export."""
    try:
        with ZipFile(BytesIO(data)) as archive:
            parts = _sheet_parts(archive, subject=subject)
            with closing(load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)) as book:
                # Read-only worksheets don't expose mergeCells; their package
                # path lets us verify the same XML without expanding merges.
                if ({sheet._worksheet_path for sheet in book.worksheets} != parts
                        or len(book.worksheets) != len(book.sheetnames)
                        or len(book.worksheets) != len(parts)):
                    raise ContractSourceError(f"{subject}: нарушена структура листов XLSX.")
                found = False
                for sheet in book.worksheets:
                    merges = _sheet_layout(archive, sheet._worksheet_path, subject=subject)
                    sheet.reset_dimensions()
                    current = False
                    for number, cells in enumerate(sheet.iter_rows(), start=1):
                        if any(cell.data_type == "f" for cell in cells):
                            raise ContractSourceError(f"{subject}: в таблице XLSX обнаружены формулы.")
                        # Retain even empty Excel errors until we know the header
                        # and the positions of all projected and witness columns.
                        values = tuple(
                            cell for cell in cells
                            if cell.data_type == "e" or (cell.value is not None and _clean(str(cell.value)))
                        )
                        if not values:
                            continue
                        if not current:
                            if found or sheet.sheet_state != "visible":
                                raise ContractSourceError(
                                    f"{subject}: в XLSX нужен один лист с данными, без скрытых листов с данными."
                                )
                            current = found = True
                        yield number, values, merges
        if not found:
            raise ContractSourceError(f"{subject}: в XLSX нет заголовков и данных.")
    except ContractSourceError:
        raise
    except Exception:
        # Workbook or XML diagnostics can contain cell values and worksheet names.
        raise ContractSourceError(f"{subject}: не удалось прочитать ZIP-контейнер XLSX.") from None


def _check_cells(cells: _Row, required: list[int], blankable: set[int], *, subject: str = _DRIVERS) -> None:
    for cell in cells:
        if cell.data_type == "e" and cell.column in required:
            if cell.value is None and cell.column in blankable:
                continue
            kind = "без значения" if cell.value is None else "с кодом ошибки"
            if cell.value == "#N/A":
                kind = "нет доступного значения"
            elif cell.value == "#NULL!":
                kind = "пустое пересечение"
            elif cell.value in {"#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!"}:
                kind = "ошибка расчёта Excel"
            raise ContractSourceError(
                f"{subject}: ошибка ячейки XLSX (строка {cell.row}, столбец {cell.column}, {kind})."
            )


def _excel_header(value: str) -> str:
    """Only whole technical attribute names or a complete parent/leaf path."""
    label = _header(re.sub(r"[\u200b\ufeff\u00ad]", "", value))
    if label.removesuffix(":").strip() in {_TERMS, "условияработы"}:
        return _TERMS
    group = "работасзадолженностью"
    if label == group:
        return _GROUP
    if label in {f"{_GROUP} комментарий", f"{group}комментарий"}:
        return _DEBT
    return _header(label.replace(group, _GROUP)) if group in label else label


def _header_anchors(
    first: int, merges: list[CellRange], *, subject: str = _DRIVERS,
) -> dict[tuple[int, int], tuple[int, int]]:
    """Only the top-left cell of a merge supplies a value, never its padding."""
    anchors = {}
    for region in merges:
        if region.max_row < first:
            continue
        if region.min_row < first:
            raise ContractSourceError(f"{subject}: объединение пересекает начало заголовков XLSX.")
        if region.max_row > first + 1:
            raise ContractSourceError(f"{subject}: в данных XLSX есть объединённые ячейки.")
        anchor = region.min_row, region.min_col
        for position in region.cells:
            if position in anchors:
                raise ContractSourceError(f"{subject}: пересекающиеся объединённые заголовки XLSX.")
            anchors[position] = anchor
    return anchors


def _terms_hint(label: str) -> str:
    """Expose the distinction between similarly named fields, not free-form text."""
    if not label:
        return "-"
    if label == _TERMS:
        return "Условия работы"
    if label in {"условие работы", "условиеработы"}:
        return "Условие работы"
    if label in {"наименование", "значение", "дата", "код", "комментарий"}:
        return label
    words = {
        "условия", "условие", "условий", "условию", "работы", "работа", "работе", "работ",
        "основное", "основные", "текущие", "текущее", "предыдущие", "предыдущее",
        "плановые", "плановое", "новые", "новое", "дата", "начала", "окончания",
        "изменения", "действия", "водителя", "водителей", "водитель", "по", "для",
        "на", "в", "при", "с", "без", "и", "умолчанию", "аренды", "выкупа", "график",
        "яндекс", "такси", "основной", "вид", "тип", "наименование", "комментарий",
        "подразделение", "автомобиля", "тс", "последнее", "последние", "парка",
    }
    parts = re.findall(r"[а-я]+|[^а-я\s]+", label)
    return " ".join(word if word in words else "?" for word in parts[:10]) or "?"


def _header_rows(rows: Iterator[_SheetRow]) -> tuple[list[str], int, bool, bool]:
    unreadable: set[int] = set()
    blank_padding = False

    def labels(cells: _Row) -> dict[int, str]:
        nonlocal blank_padding
        result = {}
        for cell in cells:
            position = cell.row, cell.column
            if anchors.get(position, position) != position:
                # A 1C writer can emit error-typed cells under the merge.
                # A real, different caption there is a conflicting source.
                if cell.data_type != "e":
                    raise ContractSourceError(
                        f"Водители: конфликт заголовков внутри объединения XLSX ({cell.coordinate})."
                    )
                # A valueless <c t="e"/> inside a merge is structural padding.
                # A real Excel error such as #N/A always has a nonempty payload.
                if cell.value is None:
                    blank_padding = True
                continue
            if cell.data_type == "e":
                unreadable.add(cell.column)
                result[cell.column] = ""
            else:
                result[cell.column] = _excel_header(str(cell.value))
        return result

    first, top, merges = next(rows)
    anchors = _header_anchors(first, [m for m in merges if m.min_row == first])
    title = [cell for cell in top if cell.data_type != "e"]
    if len(title) == 1 and _header(str(title[0].value)) in _TITLES and len(labels(top)) == 1:
        following = next(rows, None)
        if following is None:
            raise ContractSourceError("Водители: в XLSX нет заголовков ФИО, условий работы и комментария по задолженности.")
        first, top, merges = following
    logger.info(
        "Contract pilot drivers XLSX: first_row=%d top_cells=%d top_errors=%d vertical=%d horizontal=%d",
        first, len(top), sum(c.data_type == "e" for c in top),
        sum(m.min_row != m.max_row for m in merges), sum(m.min_col != m.max_col for m in merges),
    )
    anchors = _header_anchors(first, merges)
    parents = labels(top)
    two_levels = (_GROUP in parents.values() and _DEBT not in parents.values()) or any(
        region.min_row == first and region.max_row == first + 1 for region in merges
    )
    last = first + int(two_levels)
    leaves = {}
    if two_levels:
        lower = next(rows, None)
        if lower is None or lower[0] != last:
            raise ContractSourceError("Водители: не подтверждена нижняя строка заголовков XLSX.")
        logger.info(
            "Contract pilot drivers XLSX: lower_cells=%d lower_errors=%d",
            len(lower[1]), sum(c.data_type == "e" for c in lower[1]),
        )
        leaves = labels(lower[1])
    # A horizontal group is a path prefix, never a scalar value in its
    # leftmost column. Only the actual merge proves which leaves it covers.
    groups = {r.min_col: r.max_col for r in merges if r.min_row == first and r.min_col < r.max_col}
    width = max(parents.keys() | leaves.keys())
    headers = []
    terms_paths = []
    for column in range(1, width + 1):
        _, anchor = anchors.get((first, column), (first, column))
        parent = parents.get(anchor, "")
        leaf = leaves.get(column)
        if any("услови" in h and "работ" in h for h in (parent, leaf or "")):
            terms_paths.append((column, anchor, groups.get(anchor, anchor),
                                _terms_hint(parent), _terms_hint(leaf or "")))
        if leaf is None:
            label = "" if anchor in groups else parent
        elif parent == _GROUP and leaf == "комментарий":
            label = _DEBT
        elif parent == _TERMS and leaf in {"наименование", "значение"}:
            label = _TERMS
        else:
            label = leaf
        headers.append(label)
    logger.info("Contract pilot drivers XLSX: terms paths (col,start,end,parent,leaf)=%s", terms_paths)
    # The standard 1C driver directory uses a singular caption in its own
    # vertical header and a separately qualified Yandex column. Never use a
    # grouped subfield, a partial match or a column number as the generic field.
    if _TERMS not in parents.values() and _TERMS not in leaves.values() and two_levels:
        generic = [
            i for i, label in parents.items()
            if label == "условие работы" and i not in groups and i not in unreadable
            and anchors.get((last, i)) == (first, i)
        ]
        if len(generic) == 1:
            headers[generic[0] - 1] = _TERMS
            logger.info("Contract pilot drivers XLSX: generic work terms column=%d", generic[0])
    for column in unreadable:
        headers[column - 1] = ""
    if any(region.max_row > last for region in merges):
        raise ContractSourceError("Водители: в данных XLSX есть объединённые ячейки.")
    logger.info(
        "Contract pilot drivers XLSX: columns=%d levels=%d names=%d codes=%d terms=%d debt=%d comments=%d",
        len(headers), 1 + int(two_levels), sum(h in _NAMES for h in headers), headers.count("код"),
        headers.count(_TERMS), headers.count(_DEBT), headers.count("комментарий"),
    )
    # Diagnostics are restricted to column positions and a fixed vocabulary.
    # Do not log arbitrary headers, worksheet names or cell values.
    tokens = ("наименование", "водитель", "фио", "код", "услови", "работ", "задолж", "коммент")
    hints = [
        (i, tuple(t for t in tokens if t in name)) for i, name in enumerate(headers, 1)
        if any(t in name for t in tokens)
    ]
    logger.info("Contract pilot drivers XLSX: unreadable_headers=%s markers=%s", sorted(unreadable), hints)
    return headers, last, bool(unreadable), blank_padding


def _code(value: str) -> str:
    value = _clean(value)
    return value.replace(" ", "") if _GROUPED_CODE.fullmatch(value) else value


def _project_rows(
    rows: Iterator[_SheetRow], fields: list[str], visible: tuple[tuple[str, ...], ...],
    form_headers: tuple[str, ...],
) -> str:
    headers, last_header, damaged_headers, blank_padding = _header_rows(rows)
    names = [name for name in headers if name in _NAMES]
    if len(names) != 1:
        raise ContractSourceError("Водители: в XLSX не подтверждён единственный заголовок ФИО.")
    excel_name = names[0]
    form_names = [name for name in fields if name in _NAMES]
    if len(form_names) != 1:
        raise ContractSourceError("Водители: не подтверждено единственное поле ФИО в видимой форме.")
    form_name = form_names[0]
    headers[headers.index(excel_name)] = form_name
    if not damaged_headers and _DEBT not in headers and _DEBT in fields:
        # A plain comment needs both the complete header path from the form
        # across all columns and a matching visible nonempty debt value.
        proven = [form_name if _header(field) in _NAMES else _header(field) for field in form_headers]
        debt_index = fields.index(_DEBT)
        visible_debt = any(len(row) == len(fields) and _clean(row[debt_index]) for row in visible)
        if proven.count(_DEBT) == 1 and visible_debt and headers == [
            "комментарий" if field == _DEBT else field for field in proven
        ]:
            headers = proven
    selected = list(dict.fromkeys((form_name, _TERMS, _DEBT, *fields)))
    if headers.count(_TERMS) != 1:
        # This book will be rejected. Count types, never values, to distinguish
        # empty/error spreadsheet cells from a missing header in the same run.
        candidates = {
            i for i, h in enumerate(headers, 1)
            if ("услови" in h and "работ" in h) or h in selected
        }
        types = Counter(
            (cell.column, cell.data_type if cell.data_type in {"n", "s", "d", "b", "e"} else "?")
            for _, row, _ in islice(rows, 50) for cell in row if cell.column in candidates
        )
        logger.info("Contract pilot drivers XLSX: candidate types (col,type,count)=%s",
                    [(col, kind, n) for (col, kind), n in sorted(types.items())])
    indices = [_index(headers, field) + 1 for field in selected]

    # Only the two nullable fields may share the merged header's blank
    # encoding. Name, witness code and nonempty errors are still mandatory checks.
    blankable = {indices[1], indices[2]} if blank_padding else set()
    logger.info("Contract pilot drivers XLSX: verified header positions=%s blank_padding=%s", indices, blank_padding)
    text = StringIO(newline="")
    writer = csv.writer(text, delimiter="\t", lineterminator="\r\n")
    writer.writerow(selected)
    for expected_row, (number, row, _) in enumerate(rows, last_header + 1):
        if number != expected_row:
            raise ContractSourceError("Водители: внутри данных XLSX есть пустая строка.")
        cells = {cell.column: cell for cell in row}
        if max(cells) > len(headers):
            raise ContractSourceError("Водители: в строке XLSX есть данные за границами заголовков.")
        _check_cells(row, indices, blankable)
        if indices[0] not in cells or not isinstance(cells[indices[0]].value, str):
            raise ContractSourceError("Водители: в заполненной строке XLSX отсутствует текстовое ФИО.")
        values = []
        for field, column in zip(selected, indices):
            cell = cells.get(column)
            value = "" if cell is None or cell.value is None else str(cell.value)
            if field == "код" and cell is not None:
                if type(cell.value) is int and re.fullmatch(r"0{2,64}", cell.number_format):
                    value = value.zfill(len(cell.number_format))
                value = _code(value)
            values.append(value)
        writer.writerow(values)
    return text.getvalue()


def verify_driver_excel(
    data: bytes, *, base: str, attempt_id: str, captured_at: datetime,
    visible: tuple[tuple[str, ...], ...], columns: tuple[str, ...],
    form_headers: tuple[str, ...] = (), expected_count: int | None = None,
) -> DriverExport:
    """Validate workbook layout, then apply the same form witness as text exports."""
    _check_container(data)
    fields = [_header(field) for field in columns]
    with closing(_read_book(data)) as rows:
        text = _project_rows(rows, fields, visible, form_headers)
    witness = tuple(
        tuple(_code(value) if field == "код" else value for field, value in zip(fields, row))
        if len(row) == len(fields) else row
        for row in visible
    )
    export = verify_driver_export(
        text, base=base, attempt_id=attempt_id, captured_at=captured_at,
        visible=witness, columns=columns, expected_count=expected_count,
    )
    return replace(export, source_sha256=sha256(data).hexdigest())
