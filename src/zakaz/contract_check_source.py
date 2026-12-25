"""Validate primary 1C lists and the corresponding journal or card evidence."""

import csv
import hashlib
import io
import json
import re
from collections import Counter, deque
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Sequence
from zoneinfo import ZoneInfo

from .domain import normalize_plate

if TYPE_CHECKING:
    from .contract_drivers import DriverExport

BASES = ("Alpha", "Beta", "Gamma")
STATUS_COLUMNS = ("Гос. номер", "Подразделение", "Статус", "Водитель")
# Complete native schemas from the three archived export samples. A dispatched
# "Check all" click alone does not prove that e.g. the parent reference was included.
_STATUS_TRAILING_COLUMNS = (
    "Файлы", "ВиновностьВДТП", "Планируемая стоимость", "Фактическая стоимость",
    "Планируемый срок ремонта", "Фактический срок окончания ремонта", "СТС, Дата выдачи",
    "СТС, Действителен до", "Серия", "Номер", "Дата выдачи", "Действителен до", "Страховщик",
    "Премия", "Серия, номер", "Дата выдачи", "Действителен до", "Номер", "Дата выдачи",
    "Действителен до",
)
# Position matters: a date in an identifier field cannot prove column alignment.
_STATUS_TRAILING_TYPES = (
    "text", "text", "amount", "amount", "timing", "timing", "required_date", "date",
    "identifier", "identifier", "date", "date", "text", "amount", "identifier",
    "date", "date", "identifier", "date", "date",
)
_NATIVE_LOCAL_DATE = re.compile(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}")
_NATIVE_AMOUNT = re.compile(r"[+-]?[0-9]+(?: [0-9]{3})*(?:[.,][0-9]+)?")
_RECORD_STATUS_COLUMNS = (
    "Гос. номер", "Организация", "Подразделение", "Куратор", "Тип использования ТС",
    "Марка/Модель", "Регион", "Год выпуска", "Тип КПП", "Объем двигателя", "Тип салона", "ГБО",
    "Брендирование", "Лицензиат", "Плановая сумма аренды", "Водитель", "Статус", "Подстатус",
    "Ответственный", "Статус ремонта", "Детализация", "Причина", "Дата", "Кол дней в статусе",
    "Превышение дней в статусе", "Кол дней в подстатусе", "Превышение дней в подстатусе",
    "Дней с осмотра", "Пробег", "Комментарий",
) + _STATUS_TRAILING_COLUMNS
_MIX_STATUS_COLUMNS = (
    "Гос. номер", "Организация", "Подразделение", "Куратор", "Марка/Модель", "Регион",
    "Год выпуска", "Тип КПП", "Объем двигателя", "Тип салона", "ГБО", "Брендирование",
    "Лицензиат", "Плановая сумма аренды", "Водитель", "Статус", "Ответственный", "Адрес",
    "Причина", "Дата", "Кол дней в статусе", "Превышение дней в статусе", "Дней с осмотра",
    "Пробег", "Комментарий",
) + _STATUS_TRAILING_COLUMNS
NATIVE_STATUS_COLUMNS = {
    "Alpha": _RECORD_STATUS_COLUMNS, "Beta": _RECORD_STATUS_COLUMNS, "Gamma": _MIX_STATUS_COLUMNS,
}
NATIVE_CONTRACT_COLUMNS = (
    "Дата", "Номер", "Статус", "ТС", "Водитель", "Организация", "Контрагент", "Лицензиат",
    "Стоимость аренды в сутки", "Начало действия", "Окончание действия", "Пользователь",
    "Договор-основание", "Сумма выкупа",
)
_NATIVE_COMMENT_COLUMNS = {len(cols): cols.index("Комментарий") for cols in NATIVE_STATUS_COLUMNS.values()}
CONTRACT_COLUMNS = (
    "Номер", "Дата", "Статус", "ТС", "Водитель", "Начало действия", "Окончание действия",
)
_FORMS = {
    "statuses": ("Статусы ТС: Автомобили", STATUS_COLUMNS, {"Статус": "На линии"}),
    "contracts": ("Договоры", CONTRACT_COLUMNS, {}),
}
_PLATE_LETTERS = "[АВЕКМНОРСТУХ]"
_PLATE = re.compile(
    rf"{_PLATE_LETTERS}[0-9]{{3}}{_PLATE_LETTERS}{{2}}-?[0-9]{{2,3}}"
    rf"|{_PLATE_LETTERS}{{2}}[0-9]{{3}}-?[0-9]{{2}}"
    rf"|[0-9]{{4}}{_PLATE_LETTERS}{{2}}-?[0-9]{{2}}"
)
_VEHICLE = re.compile(r"([A-ZА-Я0-9 ]+(?:-[0-9]{2,3})?)(?: +[-–—] +[0-9]+)?")
_PARENT_REFERENCE = re.compile(
    r"Договор(?: .+)? (\S+) от (\d{2}\.\d{2}\.\d{4} \d{1,2}:\d{2}:\d{2})",
)
_RUN_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_ATTEMPT_ID = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
_DOCUMENT_TIMESTAMP = re.compile(
    r"(?:[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{1,2}|[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2})"
    r":[0-9]{2}:[0-9]{2}"
)
MOSCOW = ZoneInfo("Europe/Moscow")
DIRECT_EXPORT_METHODS = {"statuses": "status_total", "contracts": "journal_export"}
_LEGACY_JOURNAL_METHOD = "form_count"


class ContractSourceError(ValueError):
    """Unverified 1C data. Messages must not contain document or driver values."""


class ContractGridSeamError(ContractSourceError):
    """Adjacent viewports do not prove which rows join the two pages."""


@dataclass(frozen=True)
class GridWitness:
    row_count: int
    first_row_sha256: str
    last_row_sha256: str
    ordered_rows_sha256: str
    method: str
    # Internal diagnostic only; not included in the persisted proof.
    unordered_rows_sha256: str = field(repr=False)
    base: str | None = None
    attempt_id: str | None = None
    expected_count: int | None = None
    count_source: str | None = None
    export_sha256: str | None = None

    def as_proof(self) -> dict:
        proof = {
            "row_count": self.row_count,
            "first_row_sha256": self.first_row_sha256,
            "last_row_sha256": self.last_row_sha256,
            "ordered_rows_sha256": self.ordered_rows_sha256,
            "method": self.method,
        }
        if self.method in DIRECT_EXPORT_METHODS.values() or self.method == _LEGACY_JOURNAL_METHOD:
            return {
                **proof, "base": self.base, "attempt_id": self.attempt_id,
                "expected_count": self.expected_count, "count_source": self.count_source,
                "export_sha256": self.export_sha256,
            }
        return {**proof, "at_start": True, "at_end": True}


@dataclass(frozen=True)
class ContractSnapshot:
    base: str
    run_id: str
    captured_at: datetime
    status_rows: tuple[dict, ...]
    contract_rows: tuple[dict, ...]
    exports: dict[str, dict]
    deadline_source: str = "cards"
    drivers: "DriverExport | None" = None


@dataclass(frozen=True)
class _ParsedExport:
    rows: list[dict[str, str]]
    total: int | None


def _clean(value: str) -> str:
    return " ".join(value.split())


def _key(value: str) -> str:
    return _clean(value).casefold().replace("ё", "е")


def _form(kind: str) -> tuple[str, tuple[str, ...], dict]:
    try:
        return _FORMS[kind]
    except KeyError:
        raise ContractSourceError("Неизвестный вид списка 1С") from None


def verify_native_export_columns(kind: str, raw: bytes, *, base: str) -> None:
    """Check all columns, including repeated labels, before accepting a browser export."""
    if base not in BASES or kind not in _FORMS:
        raise ContractSourceError("Неизвестная база или форма прямой выгрузки")
    expected = NATIVE_STATUS_COLUMNS[base] if kind == "statuses" else NATIVE_CONTRACT_COLUMNS
    try:
        # The browser encodes the text document as UTF-8. Only the header is needed here.
        header = raw.partition(b"\n")[0].decode("utf-8-sig")
        fields = next(csv.reader([header], delimiter="\t", strict=True), ())
    except (UnicodeError, csv.Error):
        raise ContractSourceError(f"{kind}: не удалось прочитать заголовки столбцов 1С") from None
    if Counter(map(_clean, fields)) != Counter(expected):
        raise ContractSourceError(f"{kind}: не подтверждён полный состав столбцов формы 1С")


def _column_indices(kind: str, headers: Sequence[str]) -> tuple[int, ...]:
    _, required, _ = _form(kind)
    if not headers or any(not isinstance(value, str) or not value for value in headers):
        raise ContractSourceError(f"{kind}: пустой заголовок колонки")
    if any(headers.count(name) != 1 for name in required) or (
        kind != "statuses" and len(set(headers)) != len(headers)
    ):
        raise ContractSourceError(f"{kind}: обязательные колонки отсутствуют или повторяются")
    return tuple(headers.index(name) for name in required)


def _starts_native_status_record(values: list[str], status_index: int) -> bool:
    first = _clean(values[0]) if values else ""
    return bool(
        first.isdecimal() or normalize_contract_plate(first)
        or (len(values) > status_index and _clean(values[status_index]) == "На линии")
    )


def _native_status_anchors_match(values: list[str], date_index: int) -> bool:
    # The fields immediately after «Причина» are a date, two day counters
    # and their optional overruns. They distinguish a suffix from arbitrary tabs.
    stamp, status_days, status_overrun, substatus_days, substatus_overrun = map(
        _clean, values[date_index:date_index + 5],
    )
    if not _is_native_local_date(stamp):
        return False
    days = re.compile(r"[0-9]+|[0-9]{1,3}(?: [0-9]{3})+")
    return all(days.fullmatch(value) for value in (status_days, substatus_days)) and all(
        not value or days.fullmatch(value) for value in (status_overrun, substatus_overrun)
    )


def _is_native_local_date(value: str) -> bool:
    if not _NATIVE_LOCAL_DATE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%d.%m.%Y")
    except ValueError:
        return False
    return True


def _native_status_tail_matches(tail: list[str], split_offset: int = -1) -> bool:
    date_after_split = False
    for offset, (value, field_type) in enumerate(zip(tail, _STATUS_TRAILING_TYPES, strict=True)):
        value = _clean(value)
        if not value and field_type != "required_date":
            continue
        if field_type in ("date", "required_date"):
            if not _is_native_local_date(value):
                return False
            date_after_split |= offset > split_offset
        elif field_type == "identifier" and _NATIVE_LOCAL_DATE.fullmatch(value):
            return False
        elif field_type == "amount" and not _NATIVE_AMOUNT.fullmatch(value):
            return False
        elif field_type == "timing" and not (_NATIVE_AMOUNT.fullmatch(value) or _is_native_local_date(value)):
            return False
    return date_after_split


def _read_native_reason_end(
    records: Iterator[tuple[int, list[str], bool]], start_line: int,
    reason_index: int, headers: tuple[str, ...], status_index: int,
) -> None:
    comment_index = headers.index("Комментарий")
    closing_width = len(headers) - reason_index
    width_to_comment = comment_index - reason_index + 1
    for line, values, one_line in records:
        width = len(values)
        if width == len(headers) or _starts_native_status_record(values, status_index):
            reason = "reason_record_start"
        elif not one_line:
            reason = "reason_quoted_fragment"
        elif width <= 1:
            continue
        elif width not in (closing_width, width_to_comment):
            reason = "reason_suffix_width"
        elif not _native_status_anchors_match(values, date_index=1):
            reason = "reason_suffix_fields"
        else:
            if width == width_to_comment:
                _read_native_comment_end(
                    records, line, values, comment_index, len(headers), status_index, exact_width=True,
                )
            return
        raise ContractSourceError(
            f"statuses: не подтверждены границы поля «Причина» "
            f"(reason={reason}, start_line={start_line}, line={line}, "
            f"columns={width}, closing_columns={closing_width})"
        )
    raise ContractSourceError(
        f"statuses: не подтверждены границы поля «Причина» "
        f"(reason=reason_no_end, start_line={start_line}, closing_columns={closing_width})"
    )


def _read_native_comment_end(
    records: Iterator[tuple[int, list[str], bool]], start_line: int,
    prefix: list[str], comment_index: int, columns: int, status_index: int, *,
    exact_width: bool = False, native_layout: bool = False,
) -> None:
    closing_width = columns - comment_index
    split_offset = len(prefix) - comment_index - 2
    right_width = columns - len(prefix) + 1
    right_text_field = (
        native_layout and split_offset >= 0
        and _STATUS_TRAILING_TYPES[split_offset] in ("text", "identifier")
    )
    shape = f"prefix_columns={len(prefix)}"
    if native_layout:
        shape += f", right_closing_columns={right_width}, right_text_field={int(right_text_field)}"
    previous_fragment = "none"
    only_text_continuation = True
    for line, values, one_line in records:
        width = len(values)
        if width >= comment_index + 1 or _starts_native_status_record(values, status_index):
            fragment_type, reason = "record_start", "comment_record_start"
        elif not one_line:
            fragment_type, reason = "quoted", "comment_quoted_fragment"
        elif right_text_field and width == right_width:
            # The last field of the prefix and first field of the suffix are one
            # text cell. The remaining fields must retain their exact positions.
            joined = f"{prefix[-1]}\n{values[0]}"
            tail = [*prefix[comment_index + 1:-1], joined, *values[1:]]
            field_type = _STATUS_TRAILING_TYPES[split_offset]
            date_in_identifier = field_type == "identifier" and any(
                _NATIVE_LOCAL_DATE.fullmatch(_clean(part)) for part in (prefix[-1], values[0])
            )
            if only_text_continuation and not date_in_identifier and _native_status_tail_matches(tail, split_offset):
                return
            fragment_type, reason = "right_width", "status_right_suffix_fields"
        elif width < closing_width and (not exact_width or width <= 1):
            # Legacy single-field breaks may include tabs inside the comment.
            fragment_type = "partial" if width > 1 else "single" if width else "empty"
            previous_fragment = f"{line}:{width}:{fragment_type}"
            only_text_continuation &= width <= 1
            continue
        elif exact_width and width != closing_width:
            fragment_type, reason = "suffix_width", "comment_suffix_width"
        elif native_layout and split_offset >= 0 and not _native_status_tail_matches(values[-(closing_width - 1):]):
            # A wide prefix can also be a comment containing tabs, but only if
            # the untouched block to its right still lines up as a whole.
            fragment_type, reason = "comment_width", "comment_suffix_fields"
        else:
            return
        raise ContractSourceError(
            f"statuses: не подтверждены границы комментария "
            f"(reason={reason}, start_line={start_line}, line={line}, "
            f"columns={width}, closing_columns={closing_width}, {shape}, "
            f"previous_fragment={previous_fragment}, prior_partial={int(not only_text_continuation)}, "
            f"fragment_type={fragment_type})"
        )
    raise ContractSourceError(
        f"statuses: не подтверждены границы комментария "
        f"(reason=comment_no_end, start_line={start_line}, closing_columns={closing_width}, "
        f"{shape}, previous_fragment={previous_fragment}, prior_partial={int(not only_text_continuation)})"
    )


def _tsv(kind: str, raw: bytes) -> _ParsedExport:
    try:
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        data = raw.decode(encoding).strip("\r\n")
        if "\x00" in data:
            raise ContractSourceError(f"{kind}: недопустимый символ в текстовой выгрузке")
        reader = csv.reader(io.StringIO(data, newline=""), delimiter="\t", strict=True)
        headers = tuple(_clean(value) for value in next(reader, ()))
        indices = _column_indices(kind, headers)

        def lines() -> Iterator[tuple[int, list[str], bool]]:
            previous = reader.line_num
            for values in reader:
                end = reader.line_num
                yield previous + 1, values, end == previous + 1
                previous = end

        comment_index = _NATIVE_COMMENT_COLUMNS.get(len(headers)) if kind == "statuses" else None
        if comment_index is not None and (
            indices[0] != 0 or max(indices) >= comment_index
            or headers[comment_index] != "Комментарий" or headers.count("Комментарий") != 1
        ):
            comment_index = None
        reason_index = headers.index("Причина") if kind == "statuses" and headers == _RECORD_STATUS_COLUMNS else None
        rejoined_status = False
        total = None
        rows = []
        records = lines()
        for line, values, one_line in records:
            if len(values) != len(headers):
                if kind != "statuses":
                    raise ContractSourceError(f"{kind}: повреждена строка выгрузки {line}")
                if reason_index is not None and len(values) == reason_index + 1:
                    field, field_index = "reason", reason_index
                else:
                    field, field_index = "comment", comment_index
                if field_index is None:
                    reason = "unexpected_width"
                elif not one_line or not field_index < len(values) < len(headers):
                    reason = f"{field}_prefix_width"
                elif not normalize_contract_plate(values[0]) or _clean(values[indices[2]]) != "На линии":
                    reason = f"{field}_prefix_identity"
                elif field == "comment" and reason_index is not None and not _native_status_anchors_match(
                    values, date_index=reason_index + 1,
                ):
                    # Enough tabs in «Причина» can make it look like «Комментарий».
                    reason = "comment_prefix_fields"
                else:
                    # Report columns are all before either free-text field.
                    # Consume only the verified continuation; keep the original prefix.
                    if field == "reason":
                        _read_native_reason_end(records, line, field_index, headers, indices[2])
                    else:
                        _read_native_comment_end(
                            records, line, values, field_index, len(headers), indices[2],
                            native_layout=reason_index is not None,
                        )
                    rejoined_status = True
                    reason = None
                if reason is not None:
                    raise ContractSourceError(
                        f"{kind}: повреждена строка выгрузки {line} "
                        f"(reason={reason}, columns={len(values)}, expected_columns={len(headers)})"
                    )
            if not any(value.strip() for value in values):
                raise ContractSourceError(f"{kind}: повреждена строка выгрузки {line}")
            if kind == "statuses":
                plate_index, _, status_index, _ = indices
                plate = values[plate_index]
                # The native list ends with an unlabeled count in the plate column.
                # Every other field on that line is empty, including unused columns.
                if re.fullmatch(r"[0-9]+", plate) and not any(
                    value for index, value in enumerate(values) if index != plate_index
                ):
                    if plate != str(len(rows)) or next(records, None) is not None:
                        raise ContractSourceError(
                            f"statuses: итоговый счётчик списка 1С не подтверждён "
                            f"(reason=status_total_mismatch_or_not_final, line={line}, rows={len(rows)})"
                        )
                    total = int(plate)
                    break
                if not plate.strip() or plate.strip().isdecimal() or not values[status_index].strip():
                    raise ContractSourceError(f"statuses: повреждена строка выгрузки {line}")
                rows.append({headers[index]: _clean(values[index]) for index in indices})
            else:
                rows.append(dict(zip(headers, map(_clean, values), strict=True)))
    except csv.Error:
        diagnostic = f" (reason=tsv_syntax, line={reader.line_num})" if kind == "statuses" else ""
        raise ContractSourceError(f"{kind}: не удалось прочитать текстовую выгрузку 1С{diagnostic}") from None
    except UnicodeError:
        raise ContractSourceError(f"{kind}: не удалось прочитать текстовую выгрузку 1С") from None
    if rejoined_status:
        if total is None:
            raise ContractSourceError(
                f"statuses: не подтверждён счётчик списка 1С с многострочными полями "
                f"(reason=status_total_missing, rows={len(rows)})"
            )
        _status_plates(rows)
    if not rows:
        raise ContractSourceError(f"{kind}: выгрузка 1С пуста")
    return _ParsedExport(rows, total)


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _projection(
    kind: str, rows: list[dict[str, str]], *, include_parent: bool = False,
) -> list[tuple[str, ...]]:
    _, required, _ = _form(kind)
    if kind == "contracts" and include_parent:
        return [tuple(row[column] for column in required) + (row.get("Договор-основание", ""),) for row in rows]
    return [tuple(row[column] for column in required) for row in rows]


def _witness(rows: Sequence[tuple[str, ...]], *, method: str) -> GridWitness:
    def digest(value) -> str:
        return _hash(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    return GridWitness(
        row_count=len(rows),
        first_row_sha256=digest(rows[0]),
        last_row_sha256=digest(rows[-1]),
        ordered_rows_sha256=digest(rows),
        method=method,
        unordered_rows_sha256=digest(sorted(rows)),
    )


def contract_export_witness(kind: str, raw: bytes) -> GridWitness:
    """Calculate integrity controls for a primary TSV independently verified by the operator.

    The operator must compare the selected 1C form, filters, full row count and both
    boundaries against 1C. Hashes computed here cannot attest to those observations.
    """
    return _witness(_projection(kind, _tsv(kind, raw).rows), method="manual")


def _direct_attempt(kind: str, base: str, attempt_id: object) -> str:
    if base not in BASES or not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id):
        raise ContractSourceError(f"{kind}: некорректная база 1С или попытка прямой выгрузки")
    return attempt_id


def _direct_witness(
    kind: str, raw: bytes, parsed: _ParsedExport, *, base: str, attempt_id: str,
) -> GridWitness:
    attempt_id = _direct_attempt(kind, base, attempt_id)
    # The journal has no footer. Its row_count describes the file, not a 1C total.
    expected_count = count_source = None
    if kind == "statuses":
        if parsed.total is None:
            raise ContractSourceError("statuses: требуется числовой итог в документе 1С")
        expected_count, count_source = parsed.total, "document_total"
    projected = _projection(kind, parsed.rows, include_parent=True)
    if kind == "contracts" and len(set(projected)) != len(projected):
        raise ContractSourceError("contracts: повтор строки журнала 1С")
    witness = _witness(projected, method=DIRECT_EXPORT_METHODS[kind])
    return replace(
        witness, base=base, attempt_id=attempt_id, expected_count=expected_count,
        count_source=count_source, export_sha256=_hash(raw),
    )


def direct_export_witness(
    kind: str, raw: bytes, *, base: str, attempt_id: str,
) -> GridWitness:
    """Validate a direct export, checking the numeric footer only for statuses."""
    return _direct_witness(kind, raw, _tsv(kind, raw), base=base, attempt_id=attempt_id)


class ContractGridCollector:
    """Compare the full ordered list of grid rows with the primary TSV.

    Pass contiguous observed 1C pages from «В начало» to «В конец». Each page
    must have an unambiguous overlap with the preceding page in a consistent
    direction. The caller must verify that the displayed form and filters
    remain tied to its source tab.
    """

    def __init__(self, kind: str) -> None:
        _form(kind)
        self._kind = kind
        self._rows: deque[tuple[str, ...]] = deque()
        self._last: tuple[tuple[str, ...], ...] = ()
        self._prepend: bool | None = None
        self._at_end = False

    def add_page(
        self, headers: Sequence[str], rows: Sequence[Sequence[str]], *,
        at_start: bool, at_end: bool,
    ) -> None:
        kind = self._kind
        if not all(isinstance(value, str) for value in headers):
            raise ContractSourceError(f"{kind}: повреждена шапка страницы 1С")
        indices = _column_indices(kind, tuple(map(_clean, headers)))
        expected_start = not self._last
        if self._at_end or at_start is not expected_start or type(at_end) is not bool:
            raise ContractSourceError(f"{kind}: положение страницы списка 1С не подтверждено")
        chunk = []
        for row in rows:
            if len(row) != len(headers) or not all(isinstance(value, str) for value in row):
                raise ContractSourceError(f"{kind}: повреждена строка страницы 1С")
            projected = tuple(_clean(row[index]) for index in indices)
            if not any(projected):
                raise ContractSourceError(f"{kind}: пустая строка страницы 1С")
            chunk.append(projected)
        page = tuple(chunk)
        if not page or page == self._last:
            raise ContractSourceError(f"{kind}: переход к следующей странице 1С не подтверждён")
        if not self._last:
            self._rows.extend(page)
        else:
            limit = min(len(page) - 1, len(self._last))
            overlaps = []
            for size in range(1, limit + 1):
                if self._last[-size:] == page[:size]:
                    overlaps.append((False, size))
                if page[-size:] == self._last[:size]:
                    overlaps.append((True, size))
            # At the native end the viewport may shrink without adding rows.
            # Only the already established traversal edge can explain it.
            if at_end and self._prepend is not None and len(page) < len(self._last):
                terminal_edge = self._last[:len(page)] if self._prepend else self._last[-len(page):]
                if page == terminal_edge:
                    overlaps.append((self._prepend, len(page)))
            if len(overlaps) != 1:
                raise ContractGridSeamError(f"{kind}: разрыв или неоднозначность между страницами")
            prepend, overlap = overlaps[0]
            if self._prepend is not None and prepend != self._prepend:
                raise ContractSourceError(f"{kind}: разрыв между страницами: направление обхода изменилось")
            self._prepend = prepend
            if prepend:
                self._rows.extendleft(reversed(page[:-overlap]))
            else:
                self._rows.extend(page[overlap:])
        self._last = page
        self._at_end = at_end

    def finish(self) -> GridWitness:
        if not self._at_end:
            raise ContractSourceError(f"{self._kind}: конец списка 1С не подтверждён")
        return _witness(tuple(self._rows), method="grid")


def _validated_run_id(base: str, run_id: object) -> str:
    if base not in BASES or not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ContractSourceError("Некорректная база 1С или идентификатор запуска")
    return run_id


def _timestamp(value: object) -> datetime:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.utcoffset() is not None:
                return stamp
        except ValueError:
            pass
    raise ContractSourceError("Нужно время чтения 1С с часовым поясом")


def _verified_rows(
    kind: str, raw: bytes, proof: dict, *, base: str, attempt_id: str | None,
) -> list[dict[str, str]]:
    parsed = _tsv(kind, raw)
    method = proof.get("method")
    if type(proof.get("row_count")) is not int:
        raise ContractSourceError(f"{kind}: не подтверждено количество строк списка 1С")
    if attempt_id is not None:
        witness = _direct_witness(kind, raw, parsed, base=base, attempt_id=attempt_id)
        if kind == "contracts" and method == _LEGACY_JOURNAL_METHOD:
            # Reproduce the original v2 proof on replay, never on a new capture.
            witness = replace(
                witness, method=_LEGACY_JOURNAL_METHOD, expected_count=witness.row_count,
                count_source=_LEGACY_JOURNAL_METHOD,
            )
        if witness.expected_count is not None and type(proof.get("expected_count")) is not int:
            raise ContractSourceError(f"{kind}: не подтверждён способ контроля прямой выгрузки")
    else:
        if method not in ("manual", "grid") or proof.get("at_start") is not True or proof.get("at_end") is not True:
            raise ContractSourceError(f"{kind}: отсутствует контроль полноты списка 1С")
        witness = _witness(_projection(kind, parsed.rows), method=method)
    if proof != witness.as_proof():
        raise ContractSourceError(f"{kind}: выгрузка не совпала с контролем полного списка 1С")
    return parsed.rows


def contract_export_metadata(
    file: Path, *, base: str, run_id: str, kind: str, captured_at: datetime, witness: GridWitness,
) -> dict:
    """Create one manifest entry from a TSV and its observed list coverage."""
    run_id = _validated_run_id(base, run_id)
    form, _, filters = _form(kind)
    stamp = _timestamp(captured_at.isoformat())
    raw = _read_file(file, kind)
    proof = witness.as_proof()
    attempt_id = None
    if DIRECT_EXPORT_METHODS[kind] == witness.method:
        attempt_id = _direct_attempt(kind, base, witness.attempt_id)
        stamp = stamp.astimezone(MOSCOW)
    _verified_rows(kind, raw, proof, base=base, attempt_id=attempt_id)
    return {
        "base": base,
        "run_id": run_id,
        "form": form,
        "captured_at": stamp.isoformat(),
        "filters": dict(filters),
        "search": "",
        "selected_only": False,
        "all_columns": True,
        "file": file.name,
        "sha256": _hash(raw),
        "proof": proof,
    }


def direct_package_run_id(manifest: dict) -> str:
    """Derive a direct package identity from all evidence except the generated IDs."""
    identity = {key: value for key, value in manifest.items() if key != "run_id"}
    identity["exports"] = {
        kind: {key: value for key, value in metadata.items() if key != "run_id"}
        for kind, metadata in manifest["exports"].items()
    }
    return _hash(json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())


def _mapping(value: object, section: str) -> dict:
    if isinstance(value, dict):
        return value
    raise ContractSourceError(f"{section}: ожидается объект с подтверждением источника")


def _read_file(path: Path, section: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        raise ContractSourceError(f"{section}: файл источника недоступен") from None


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractSourceError("Повторяющийся ключ в манифесте выгрузки")
        result[key] = value
    return result


def _source_path(directory: Path, name: object, kind: str) -> Path:
    if not isinstance(name, str) or not name or any(char in name for char in "\\/\x00:"):
        raise ContractSourceError(f"{kind}: нужен файл в папке манифеста")
    path = directory / name
    try:
        if path.resolve().parent == directory and path.is_file() and not path.is_symlink():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    raise ContractSourceError(f"{kind}: нужен файл в папке манифеста")


def _source_identity(record: dict, base: str, run_id: str, section: str) -> None:
    if record.get("base") != base or record.get("run_id") != run_id:
        raise ContractSourceError(f"{section}: не совпала база 1С или запуск сбора")


def _source_time(record: dict, not_before: datetime, now: datetime, section: str) -> datetime:
    stamp = _timestamp(record.get("captured_at"))
    if not not_before <= stamp <= now:
        raise ContractSourceError(f"{section}: данные 1С вне времени текущей проверки")
    return stamp


def _checked_export(
    directory: Path, kind: str, record: dict, *, base: str, run_id: str,
    not_before: datetime, now: datetime, attempt_id: str | None = None,
) -> tuple[list[dict[str, str]], datetime]:
    form, _, filters = _form(kind)
    _source_identity(record, base, run_id, kind)
    stamp = _source_time(record, not_before, now, kind)
    if (
        record.get("form") != form or record.get("filters") != filters
        or record.get("search") != "" or record.get("selected_only") is not False
        or record.get("all_columns") is not True
    ):
        raise ContractSourceError(f"{kind}: неверная форма или отбор списка 1С")
    if attempt_id is not None:
        if set(record) != {
            "base", "run_id", "form", "captured_at", "filters", "search",
            "selected_only", "all_columns", "file", "sha256", "proof",
        } or record["file"] != f"{kind}.tsv":
            raise ContractSourceError(f"{kind}: некорректные поля прямой выгрузки 1С")
        if stamp.astimezone(MOSCOW).date() != now.astimezone(MOSCOW).date():
            raise ContractSourceError(f"{kind}: прямая выгрузка за другой московский день")
    raw = _read_file(_source_path(directory, record.get("file"), kind), kind)
    if record.get("sha256") != _hash(raw):
        raise ContractSourceError(f"{kind}: файл изменился после выгрузки 1С")
    rows = _verified_rows(kind, raw, _mapping(record.get("proof"), kind), base=base, attempt_id=attempt_id)
    return rows, stamp


def _day(raw: str) -> str | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        try:
            return datetime.strptime(raw, "%d.%m.%Y").date().isoformat()
        except ValueError:
            raise ContractSourceError("Некорректная дата срока в источнике 1С") from None


def _journal_day(raw: str) -> str | None:
    try:
        return _day(raw)
    except ContractSourceError:
        # A bad term needs a manual check for this vehicle, not an invented date.
        return raw


def _document_date(raw: str) -> str:
    try:
        stamp = datetime.fromisoformat(raw)
        if stamp.utcoffset() is None:
            return stamp.isoformat(timespec="seconds")
    except ValueError:
        pass
    for pattern in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(raw, pattern).isoformat(timespec="seconds")
        except ValueError:
            continue
    raise ContractSourceError("Некорректная дата документа в источнике 1С")


def normalize_contract_plate(raw: object) -> str:
    """Whole registration in one of the three formats seen in 1C.

    The vehicle field can append a numeric vehicle code after a spaced dash.
    """
    match = _VEHICLE.fullmatch(_clean(raw).upper()) if isinstance(raw, str) else None
    if not match:
        return ""
    plate = "-".join(normalize_plate(part) for part in match[1].split("-"))
    return plate.replace("-", "") if _PLATE.fullmatch(plate) else ""


def _status_plates(rows: list[dict[str, str]]) -> list[str]:
    plates = []
    seen = set()
    for index, row in enumerate(rows, 1):
        plate = normalize_contract_plate(row["Гос. номер"])
        if row["Статус"] != "На линии":
            reason = "status_filter"
        elif not plate:
            reason = "status_plate"
        elif plate in seen:
            reason = "status_duplicate"
        else:
            seen.add(plate)
            plates.append(plate)
            continue
        raise ContractSourceError(f"statuses: не подтверждена строка статусов {index} (reason={reason})")
    return plates


def _status_rows(rows: list[dict[str, str]], base: str) -> tuple[dict, ...]:
    return tuple(
        {
            "base": base, "source": "Статусы ТС: Автомобили", "plate": plate,
            "division": row["Подразделение"], "status": row["Статус"], "driver": row["Водитель"],
        }
        for row, plate in zip(rows, _status_plates(rows), strict=True)
    )


def _contract_rows(rows: list[dict[str, str]], base: str, *, journal: bool = False) -> tuple[dict, ...]:
    result = []
    document_dates: dict[str, list[str]] = {}
    parse_day = _journal_day if journal else _day
    for index, row in enumerate(rows, 1):
        if not row["Номер"] or not row["Статус"]:
            raise ContractSourceError(f"contracts: не подтверждена строка договора {index}")
        status = row["Статус"]
        if journal and not _DOCUMENT_TIMESTAMP.fullmatch(row["Дата"]):
            raise ContractSourceError(f"contracts: не подтверждены дата и время документа в строке {index}")
        document_date = _document_date(row["Дата"])
        document_dates.setdefault(row["Номер"], []).append(document_date)
        result.append({
            "base": base, "source": "Договоры", "plate": normalize_contract_plate(row["ТС"]),
            "vehicle": row["ТС"],
            "driver": row["Водитель"], "number": row["Номер"], "status": status,
            "kind": "supplemental" if _key(status) == "дополнительное соглашение" else "primary",
            "document_date": document_date, "starts_on": parse_day(row["Начало действия"]),
            "ends_on": parse_day(row["Окончание действия"]), "extended_to": None, "card_checked": False,
            "parent_contract_reference": row.get("Договор-основание") or None,
        })
    for row in result:
        number, written_date = _parent_identity(row["parent_contract_reference"], document_dates)
        row["parent_contract_number"] = number
        row["parent_contract_date"] = written_date
    return tuple(result)


def _parent_identity(
    reference: str | None, document_dates: dict[str, list[str]],
) -> tuple[str | None, str | None]:
    if not reference:
        return None, None
    direct_dates = document_dates.get(reference, ())
    if len(direct_dates) == 1:
        return reference, direct_dates[0]
    match = _PARENT_REFERENCE.fullmatch(reference)
    if match:
        number, raw_date = match.groups()
        try:
            written_date = _document_date(raw_date)
        except ContractSourceError:
            return None, None
        if document_dates.get(number, ()).count(written_date) == 1:
            return number, written_date
    return None, None


def _card_text(card: dict, key: str) -> str:
    value = card.get(key)
    if isinstance(value, str):
        return _clean(value)
    raise ContractSourceError("cards: отсутствует поле проверенной карточки договора")


def parse_contract_lists(
    base: str, statuses: bytes, contracts: bytes,
) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    """Read the real list fields to identify exactly which extension cards are needed."""
    return _status_rows(_tsv("statuses", statuses).rows, base), _contract_rows(_tsv("contracts", contracts).rows, base)


def _contract_identity(row: dict) -> tuple:
    return (
        row["number"], row["document_date"], row["plate"], _key(row["driver"]),
        _key(row["status"]), row["starts_on"],
    )


def _attach_extensions(
    rows: tuple[dict, ...], cards: object, *, base: str, run_id: str,
    not_before: datetime, now: datetime,
) -> datetime:
    if not isinstance(cards, list):
        raise ContractSourceError("cards: ожидается список проверенных карточек")
    latest = not_before
    by_identity: dict[tuple, list[dict]] = {}
    for row in rows:
        by_identity.setdefault(_contract_identity(row), []).append(row)
    for raw in cards:
        card = _mapping(raw, "cards")
        _source_identity(card, base, run_id, "cards")
        latest = max(latest, _source_time(card, not_before, now, "cards"))
        raw_dates = card.get("extension_dates")
        if (
            card.get("form") != "Договор"
            or _key(_card_text(card, "extension_column")) != "продлен до"
            or card.get("extension_table_complete") is not True or not isinstance(raw_dates, list)
            or not all(isinstance(value, str) and value.strip() for value in raw_dates)
        ):
            raise ContractSourceError("cards: не подтверждена полная таблица «Продлен до»")
        extensions = [_day(_clean(value)) for value in raw_dates]
        extended_to = max((value for value in extensions if value is not None), default=None)
        end_on_card = _day(_card_text(card, "ends_on"))
        effective_end = max((value for value in (end_on_card, extended_to) if value), default=None)
        plate = normalize_contract_plate(_card_text(card, "plate"))
        identity = (
            _card_text(card, "number"), _document_date(_card_text(card, "document_date")), plate,
            _key(_card_text(card, "driver")), _key(_card_text(card, "status")),
            _day(_card_text(card, "starts_on")),
        )
        matches = [
            row for row in by_identity.get(identity, ()) if row["ends_on"] in (end_on_card, effective_end)
        ]
        if not plate or len(matches) != 1 or matches[0]["card_checked"]:
            raise ContractSourceError("cards: карточка не совпала однозначно со строкой журнала")
        matches[0]["extended_to"] = extended_to
        matches[0]["card_checked"] = True
    return latest


def _checked_drivers(
    directory: Path, entry: dict, base: str, run_id: str, attempt_id: str,
    not_before: datetime, now: datetime,
) -> "DriverExport":
    from .contract_drivers import DriverExport, read_projection

    record = _mapping(entry, "drivers")
    _source_identity(record, base, run_id, "drivers")
    stamp = _source_time(record, not_before, now, "drivers")
    if (set(record) != {"base", "run_id", "form", "attempt_id", "captured_at", "file",
                        "sha256", "source_sha256", "row_count", "expected_row_count"}
            or record["form"] != "Водители" or record["file"] != "drivers.tsv"
            or record["attempt_id"] != attempt_id
            or stamp.astimezone(MOSCOW).date() != now.astimezone(MOSCOW).date()
            or not isinstance(record["source_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", record["source_sha256"])):
        raise ContractSourceError("Водители: неверная форма, дата или попытка сбора.")
    raw = _read_file(_source_path(directory, record["file"], "drivers"), "drivers")
    if _hash(raw) != record["sha256"]:
        raise ContractSourceError("Водители: файл изменился после выгрузки.")
    rows = read_projection(raw)
    expected = record["expected_row_count"]
    if (type(record["row_count"]) is not int or len(rows) != record["row_count"]
            or expected is not None and (type(expected) is not int or expected != len(rows))):
        raise ContractSourceError("Водители: неверное количество строк справочника.")
    return DriverExport(base, attempt_id, stamp, rows, record["source_sha256"], expected)


def read_contract_snapshot(
    manifest_path: Path, *, base: str, now: datetime, not_before: datetime,
) -> ContractSnapshot:
    """Read a verified bundle from a single current 1C run.

    Manifest version 1 has `run_id`, `base`, `exports` keyed by `statuses` and
    `contracts`, and `cards`. Use contract_export_metadata for both entries.
    Cards are optional and have base, run_id, captured_at, form='Договор',
    number, document_date, plate, driver, status, starts_on, ends_on,
    extension_column='Продлен до', extension_table_complete=true and
    extension_dates (empty when the confirmed table has no extensions).
    Version 2 ties both documents to one attempt and uses the journal deadline.
    Only older v2 journals carry a separate form count.
    Version 3 additionally binds a projected drivers directory to that attempt.
    """
    if not_before.utcoffset() is None or now.utcoffset() is None or not_before > now:
        raise ContractSourceError("Некорректное окно текущей проверки 1С")
    try:
        raw = _read_file(manifest_path, "manifest")
        manifest = _mapping(json.loads(raw, object_pairs_hook=_unique_pairs), "manifest")
    except (UnicodeError, json.JSONDecodeError):
        raise ContractSourceError("Некорректный JSON манифеста выгрузки") from None
    version = manifest.get("version")
    if type(version) is not int or version not in (1, 2, 3):
        raise ContractSourceError("Неизвестная версия манифеста выгрузки")
    run_id = _validated_run_id(base, manifest.get("run_id"))
    _source_identity(manifest, base, run_id, "manifest")
    exports = _mapping(manifest.get("exports"), "exports")
    attempt_id = None
    if version in (2, 3):
        required = set(DIRECT_EXPORT_METHODS)
        if version == 3:
            required.add("drivers")
        if (
            set(manifest) != {"version", "base", "run_id", "exports", "cards", "deadline_source", "attempt_id"}
            or manifest["deadline_source"] != "journal" or manifest["cards"] != []
            or set(exports) != required
        ):
            raise ContractSourceError("manifest: некорректные поля прямой выгрузки 1С")
        attempt_id = _direct_attempt("manifest", base, manifest["attempt_id"])
    elif "attempt_id" in manifest or "deadline_source" in manifest:
        raise ContractSourceError("manifest: смешаны прямая выгрузка и пакет с карточками")
    status_export = _mapping(exports.get("statuses"), "statuses")
    contract_export = _mapping(exports.get("contracts"), "contracts")
    if status_export.get("sha256") == contract_export.get("sha256"):
        raise ContractSourceError("exports: для двух списков указана одна выгрузка 1С")
    directory = manifest_path.parent.resolve()
    status_raw, status_time = _checked_export(
        directory, "statuses", status_export, base=base, run_id=run_id, not_before=not_before, now=now,
        attempt_id=attempt_id,
    )
    contract_raw, contract_time = _checked_export(
        directory, "contracts", contract_export, base=base, run_id=run_id,
        not_before=not_before, now=now, attempt_id=attempt_id,
    )
    if version in (2, 3) and run_id != direct_package_run_id(manifest):
        raise ContractSourceError("manifest: идентификатор не совпал с доказательствами прямой выгрузки 1С")
    status_rows = _status_rows(status_raw, base)
    contract_rows = _contract_rows(contract_raw, base, journal=version in (2, 3))
    captured_at = max(status_time, contract_time)
    if version in (2, 3):
        drivers = None
        if version == 3:
            drivers = _checked_drivers(
                directory, exports["drivers"], base, run_id, attempt_id, captured_at, now,
            )
            captured_at = drivers.captured_at
        return ContractSnapshot(base, run_id, captured_at, status_rows, contract_rows, exports, "journal", drivers)
    captured_at = _attach_extensions(
        contract_rows, manifest.get("cards", []), base=base, run_id=run_id, not_before=captured_at, now=now,
    )
    return ContractSnapshot(base, run_id, captured_at, status_rows, contract_rows, exports)
