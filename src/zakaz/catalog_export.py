"""Parse the native 1C catalogue export, without making a claim about source coverage."""

import csv
import logging
import re
from collections.abc import Generator, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from io import StringIO
from itertools import combinations

from openpyxl.cell.read_only import ReadOnlyCell

from .catalog_store import CatalogKind
from .contract_check_source import ContractSourceError
from .driver_excel import _MAX_COLUMNS, _MAX_FILE_BYTES, _MAX_ROWS, _check_container, _read_book
from .one_c_fleet_export import _row_count

_SUBJECT = "Справочник 1С"
_TITLES = {
    "works": {"автоработы", "список авторабот", "номенклатура", "список номенклатуры"},
    "materials": {"номенклатура", "список номенклатуры"},
}
_HEADERS = ("наименование", "код", "артикул", "услуга")
_SERVICE_FLAGS = {"works": {"да", "true", "1"}, "materials": {"нет", "false", "0"}}
_Cell = str | ReadOnlyCell | None
_Row = tuple[_Cell, ...]
_Item = tuple[str, str, str]
_MATERIAL_PREFIX = ("наименование", "код", "бренд", "артикул", "услуга")
# Whitespace shared by the rendered grid and a text report, without the
# extra control separators of str.split() or the BOM matched by JS \s.
_DISPLAY_SPACES = " \t\r\n\v\f\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
_DISPLAY_RUN = re.compile(f"[{_DISPLAY_SPACES}]+")
logger = logging.getLogger(__name__)


def grid_text(value: str) -> str:
    return _DISPLAY_RUN.sub(" ", value).strip(" ")


@dataclass(frozen=True)
class _Record:
    cells: _Row = ()
    literal_name: str | None = None


@dataclass(frozen=True)
class _WideRow:
    width: int
    brands: dict[_Item, set[str]]


@dataclass(frozen=True)
class CatalogCandidates:
    """Each record may have several interpretations, never several catalogue positions."""

    options: tuple[tuple[_Item, ...], ...]
    split_names: int = 0
    wide: dict[int, _WideRow] = field(default_factory=dict)
    literal_names: dict[int, tuple[str, str]] = field(default_factory=dict)

    @property
    def wide_rows(self) -> int:
        return len(self.wide)


def material_text_for_grid(data: str) -> CatalogCandidates:
    """Only for the browser: an independent grid match is mandatory for each record."""
    with closing(_tsv_rows(data, preserve_name=True)) as records:
        try:
            return _parse_rows(records, kind="materials", text=True, grid_check=True)
        except ContractSourceError:
            _log_text_shape(data)
            raise


def _log_text_shape(data: str) -> None:
    """Distinguish a cut-off report from split records without logging any cell values."""
    if len(data) > _MAX_FILE_BYTES or "\x00" in data:
        return
    reader = csv.reader(StringIO(data.removeprefix("\ufeff").strip("\r\n"), newline=""), delimiter="\t", strict=True)
    widths = []
    try:
        for row in reader:
            if len(widths) == _MAX_ROWS or len(row) > _MAX_COLUMNS:
                return
            widths.append(len(row))
    except csv.Error:
        logger.info("1C fleet selection: malformed text line=%d", reader.line_num)
        return
    header = 1 if widths and widths[0] == 1 and len(widths) > 1 else 0
    short = next((i for i in range(header + 1, len(widths)) if widths[i] < widths[header]), None)
    logger.info("1C fleet selection: chars=%d lines=%d records=%d trailing_break=%s "
                "first_short=%s adjacent_widths=%s last_widths=%s",
                len(data), reader.line_num, len(widths), data.endswith(("\r", "\n")),
                None if short is None else short + 1, [] if short is None else widths[short - 1:short + 2], widths[-3:])


def _wide_material(row: _Row, labels: tuple[str, ...]) -> _WideRow:
    # Keep whole fields together: a tab in the brand AND one in the article
    # must not turn a suffix of the article into a plausible matching ID.
    extra = len(row) - len(labels)
    result = _WideRow(len(row), {})
    if (labels[:5] != _MATERIAL_PREFIX or not 1 <= extra <= 8 or
            not all(isinstance(value, str) for value in row) or sum(map(len, row)) > 16384):
        return result
    # There must be a complete suffix after the unmerged service flag.
    # At most C(13, 4) = 715 boundary sets per row, regardless of report size.
    for service in range(4, 5 + extra):
        if row[service].strip().casefold() not in _SERVICE_FLAGS["materials"]:
            continue
        suffix = row[service + 1:]
        if len(suffix) > len(labels) - 5 and (not labels[5:] or not all(labels[5:])):
            continue
        if any(value.strip() and not title for value, title in zip(suffix, labels[5:])):
            continue
        for a, b, c in combinations(range(1, service), 3):
            name, code, brand, article = ("\t".join(row[i:j]).strip(_DISPLAY_SPACES)
                                          for i, j in ((0, a), (a, b), (b, c), (c, service)))
            if name:
                result.brands.setdefault((name, code, article), set()).add(grid_text(brand))
    return result


def _raw(cell: _Cell) -> object:
    return cell.value if isinstance(cell, ReadOnlyCell) else cell


def _display(cell: _Cell) -> str:
    value = _raw(cell)
    return "" if value is None else str(value).strip()


def _title(row: _Row, kind: CatalogKind) -> bool:
    labels = [label.casefold() for cell in row if (label := _display(cell))]
    return len(labels) == 1 and labels[0] in _TITLES[kind]


def _xlsx_rows(data: bytes, kind: CatalogKind) -> Generator[_Record, None, None]:
    _check_container(data, subject=_SUBJECT)
    with closing(_read_book(data, subject=_SUBJECT)) as records:
        previous = None
        for number, cells, merges in records:
            row: list[_Cell] = [None] * cells[-1].column
            for cell in cells:
                if cell.data_type == "e":
                    raise ContractSourceError("Справочник 1С: ошибка ячейки XLSX.")
                row[cell.column - 1] = cell
            values = tuple(row)
            if previous is None:
                title_merge = (
                    len(merges) == 1 and merges[0].min_row == merges[0].max_row == number
                    and merges[0].min_col == 1 and len(cells) == 1 and cells[0].column == 1
                    and _title(values, kind)
                )
                if merges and not title_merge:
                    raise ContractSourceError("Справочник 1С: неоднозначное объединение ячеек XLSX.")
            elif number != previous + 1:
                raise ContractSourceError("Справочник 1С: разрыв строк XLSX.")
            previous = number
            yield _Record(values)


def _tsv_rows(data: str, *, preserve_name: bool = False) -> Generator[_Record, None, None]:
    if len(data) > _MAX_FILE_BYTES or "\x00" in data:
        raise ContractSourceError("Справочник 1С: недопустимый размер или символ текстовой выгрузки.")
    document = data.removeprefix("\ufeff").strip("\r\n")
    source = StringIO(document, newline="")
    try:
        reader = csv.reader(source, delimiter="\t", strict=True)
        start = 0
        for number, row in enumerate(reader, start=1):
            if number > _MAX_ROWS or len(row) > _MAX_COLUMNS:
                raise ContractSourceError("Справочник 1С: текстовая выгрузка слишком велика.")
            if any(cell.lstrip().startswith("=") for cell in row):
                logger.info("1C fleet selection: rejected formula record=%d", number)
                raise ContractSourceError("Справочник 1С: обнаружена формула в текстовой выгрузке.")
            # A native plain-text report may contain literal quotes, not TSV
            # quoting. Retain only an actual, simple first token on this record.
            # csv.reader may have consumed several physical lines.
            literal = None
            if preserve_name:
                end = source.tell()
                if len(row) > 1 and document.startswith('"', start):
                    token = document[start:end].partition("\t")[0]
                    if token == f'"{row[0]}"' and "\n" not in token and "\r" not in token:
                        literal = token
                start = end
            yield _Record(tuple(row), literal)
    except csv.Error:
        logger.info("1C fleet selection: invalid TSV syntax line=%d", reader.line_num)
        raise ContractSourceError("Справочник 1С: повреждена текстовая выгрузка.") from None


def _header(row: _Row, kind: CatalogKind) -> tuple[tuple[str, ...], dict[str, int]]:
    values = tuple(_raw(cell) for cell in row)
    if any(value is not None and not isinstance(value, str) for value in values):
        raise ContractSourceError("Справочник 1С: ожидается строка заголовков.")
    labels = tuple(" ".join((value or "").split()).casefold() for value in values)
    columns = {label: labels.index(label) for label in _HEADERS if label in labels}
    if any(labels.count(label) > 1 for label in columns):
        raise ContractSourceError("Справочник 1С: повторяется заголовок поля выгрузки.")
    required = _HEADERS[:3] if kind == "materials" else _HEADERS[:1]
    if not all(label in columns for label in required):
        raise ContractSourceError("Справочник 1С: нет ожидаемых заголовков выгрузки.")
    return labels, columns


def _field(cell: _Cell, label: str) -> str:
    value = _raw(cell)
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip(_DISPLAY_SPACES)
    if label == "услуга" and (type(value) is bool or type(value) is int and value in (0, 1)):
        return str(value).casefold()
    if isinstance(cell, ReadOnlyCell) and label in {"код", "артикул"}:
        # Text is preferred; accept only integer identifiers whose Excel representation is known.
        if type(value) is int and 0 <= value < 10**15:
            if re.fullmatch(r"0{2,64}", cell.number_format):
                return str(value).zfill(len(cell.number_format))
            if cell.number_format in {"General", "@", "0", "#,##0"}:
                return str(value)
    raise ContractSourceError("Справочник 1С: неподтверждённый тип значения в XLSX.")


def _parse_rows(records: Iterator[_Record], *, kind: CatalogKind, text: bool,
                grid_check: bool = False) -> CatalogCandidates:
    header = next(records, _Record()).cells
    shared_works = kind == "works" and _title(header, "materials")
    if _title(header, kind):
        header = next(records, _Record()).cells
    try:
        labels, columns = _header(header, kind)
    except ContractSourceError:
        logger.info("1C fleet selection: rejected header width=%d", len(header))
        raise
    if shared_works and "услуга" not in columns:
        raise ContractSourceError("Справочник 1С: нет ожидаемых заголовков выгрузки услуг.")
    rows = []
    wide: dict[int, _WideRow] = {}
    literal_names: dict[int, tuple[str, str]] = {}
    option_count = 0
    split_names = 0
    for number, record in enumerate(records, 1):
        row = record.cells
        content = [_display(cell) for cell in row]
        # A bare number is a possible name unless a mandatory service flag is missing.
        total = _row_count(content, columns["наименование"] if "услуга" in columns else -1)
        if total is not None:
            if total != len(rows) or next(records, None) is not None:
                logger.info("1C fleet selection: rejected footer after=%d", len(rows))
                raise ContractSourceError("Справочник 1С: не подтверждён итоговый счётчик выгрузки.")
            break
        # A plain 1C text document can put a line break in its first field.
        # Keep the entire prefix, never skip it or pad a partial trailing row.
        # Only the grid can prove that the *combined* name is one real position.
        if (grid_check and text and kind == "materials" and len(row) == 1 and content[0]
                and columns.get("наименование") == 0 and "услуга" in columns):
            following = next(records, _Record()).cells
            tail = [_display(cell) for cell in following]
            logger.info("1C fleet selection: name fragment record=%d next_width=%d expected=%d",
                        number, len(following), len(labels))
            if (len(following) < len(labels) or _row_count(tail, 0) is not None
                    or tuple(value.casefold() for value in tail) == labels):
                raise ContractSourceError("Справочник 1С: не подтверждено продолжение наименования.")
            row = (row[0] + "\n" + following[0], *following[1:])
            content = [_display(cell) for cell in row]
            split_names += 1
        if grid_check and text and kind == "materials" and len(row) > len(labels):
            choices = _wide_material(row, labels)
            if choices.brands:
                option_count += sum(map(len, choices.brands.values()))
                if option_count > _MAX_ROWS:
                    raise ContractSourceError("Справочник 1С: слишком много вариантов разделения полей.")
                wide[len(rows)] = choices
                rows.append(tuple(sorted(choices.brands)))
                continue
        if len(row) > len(labels) or (text and len(row) != len(labels)):
            logger.info("1C fleet selection: rejected width record=%d actual=%d expected=%d",
                        number, len(row), len(labels))
            raise ContractSourceError("Справочник 1С: повреждена табличная строка выгрузки.")
        if any(value and not label for value, label in zip(content, labels)):
            raise ContractSourceError("Справочник 1С: данные в столбце без заголовка.")
        values = {
            label: _field(row[index], label) if index < len(row) else ""
            for label, index in columns.items()
        }
        name, code, article = (values.get(label, "") for label in _HEADERS[:3])
        if not name or (tuple(value.casefold() for value in content) == labels):
            logger.info("1C fleet selection: missing name or repeated header record=%d", number)
            raise ContractSourceError("Справочник 1С: нет наименования или повторён заголовок.")
        if "услуга" in columns and values["услуга"].casefold() not in _SERVICE_FLAGS[kind]:
            logger.info("1C fleet selection: rejected service flag record=%d blank=%s",
                        number, not values["услуга"])
            raise ContractSourceError("Справочник 1С: признак услуги не соответствует виду справочника.")
        if record.literal_name is not None and labels[:5] == _MATERIAL_PREFIX and labels.count("бренд") == 1:
            literal_names[len(rows)] = (record.literal_name, grid_text(row[2]))
        rows.append(((name, code, article),))
    if not rows:
        raise ContractSourceError("Справочник 1С: в выгрузке нет элементов.")
    return CatalogCandidates(tuple(rows), split_names, wide, literal_names)


def parse_catalog_export(data: bytes | str, *, kind: CatalogKind) -> tuple[tuple[str, str, str], ...]:
    """Return (name, code, article) for a native XLSX or TSV, in source order."""
    if kind not in _TITLES:
        raise ContractSourceError("Справочник 1С: неизвестный вид выгрузки.")
    if isinstance(data, str):
        with closing(_tsv_rows(data)) as records:
            return tuple(item for item, in _parse_rows(records, kind=kind, text=True).options)
    if isinstance(data, bytes):
        with closing(_xlsx_rows(data, kind)) as records:
            return tuple(item for item, in _parse_rows(records, kind=kind, text=False).options)
    raise ContractSourceError("Справочник 1С: ожидалась выгрузка XLSX или TSV.")
