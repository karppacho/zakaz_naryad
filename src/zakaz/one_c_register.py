"""Read the 1C order register from its native unfiltered list document."""

from __future__ import annotations

import csv
import io
import logging
import re
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
from uuid import uuid4

from zakaz.contract_check_browser import NativeExportRestoreError, export_native_text
from zakaz.contract_check_source import ContractSourceError
from zakaz.one_c_list import (
    _candidate,
    _check_cancelled,
    _clear_repeated_search,
    _list_field,
    _scan,
)
from zakaz.one_c_register_recovery import reopen_order_list
from zakaz.one_c_search import OrderCandidate, OrderChoices, _order_date_key, validated_plate
from zakaz.one_c_worker import OneCReadError


class CompleteRegister(tuple[OrderCandidate, ...]):
    """Verified native export including rows without a recognized registration."""


_PLATE_LETTER = "АВЕКМНОРСТУХABEKMHOPCTYX"
_VEHICLE = re.compile(rf"([{_PLATE_LETTER}][\s-]*[0-9]{{3}}(?:[\s-]*[{_PLATE_LETTER}]){{2}}"
                      r"[\s-]*[0-9]{2,3})(?=$|[\s,;/(-])")
_ROW_TOTAL = re.compile(r"(?:Всего|Итого|Количество) строк\s*:\s*([0-9]+|[1-9][0-9]{0,2}(?: [0-9]{3})+)", re.I)
_REGISTER_FIELDS = ("date", "number", "plate", "vin", "mileage", "reason", "total")
_HEADER_ERROR = "Состав колонок выгрузки не совпал с общим списком заказ-нарядов 1С."
_ROW_ERROR = "Повреждена строка выгрузки заказ-нарядов 1С."
_REGISTER_FAILURE_STAGES = frozenset({
    "modal", "navigation", "catalog_navigation", "operator_search", "clear_search",
    "source", "columns", "output", "parse", "restore", "hidden_filter", "reopen_today",
})
logger = logging.getLogger(__name__)


def register_failure_stage(error: BaseException) -> str:
    """Return only a fixed diagnostic code, never the contents of the exception."""
    stage = getattr(error, "register_stage", None)
    if type(stage) is str and stage in _REGISTER_FAILURE_STAGES:
        return stage
    return "export"


@contextmanager
def _at_register_stage(stage: str):
    try:
        yield
    except NativeExportRestoreError as error:
        error.register_stage = "restore"
        raise
    except Exception as error:
        if register_failure_stage(error) == "export":
            error.register_stage = stage
        raise


def _clean(value: str) -> str:
    return " ".join(value.split())


def _selected_register_columns(source) -> tuple[str, ...]:
    selected = tuple(source["columns"].get(key, "") for key in _REGISTER_FIELDS)
    available = Counter(source["headers"])
    if "" in selected or len(set(selected)) != len(selected) or any(available[label] != 1 for label in selected):
        raise ContractSourceError(_HEADER_ERROR)
    return selected


def _native_register_rows(lines, fields, cancelled):
    """Reassemble 1C text records: tabs delimit fields; quotes are literal."""
    multiline = {fields["vin"], fields["reason"]}
    last_column = len(fields) - 1
    if 0 in multiline or last_column in multiline:
        # A leading/trailing multiline field cannot be distinguished from an
        # empty physical line or the boundary between two unquoted records.
        raise ContractSourceError(_HEADER_ERROR)
    parts = []
    column = 0
    for physical_line in lines:
        if cancelled is not None:
            _check_cancelled(cancelled)
        if not physical_line.endswith("\n"):
            raise ContractSourceError(_ROW_ERROR)
        line = physical_line[:-1]
        if not parts:
            if not line:
                # UI Automation may append one LF to a complete document.
                if next(lines, None) is not None:
                    raise ContractSourceError(_ROW_ERROR)
                return
            if _ROW_TOTAL.fullmatch(_clean(line.split("\t", 1)[0])):
                yield line.split("\t")
                continue
        parts.append(line)
        column += line.count("\t")
        if column in multiline:
            continue
        if column != last_column:
            raise ContractSourceError(_ROW_ERROR)
        yield "\n".join(parts).split("\t")
        parts.clear()
        column = 0
    if parts:
        raise ContractSourceError(_ROW_ERROR)


def _parse_register(text: str, source, cancelled=None, *, selected_columns=None,
                    include_unindexed=False) -> tuple[OrderCandidate, ...]:
    if "\0" in text:
        raise ContractSourceError("Недопустимый символ в текстовой выгрузке заказ-нарядов 1С.")
    text = text.removeprefix("\ufeff")
    native = selected_columns is not None
    try:
        if native:
            if selected_columns != _selected_register_columns(source):
                raise ContractSourceError(_HEADER_ERROR)
            lines = io.StringIO(text, newline=None)
            header = next(lines, "")
            if not header.endswith("\n"):
                raise ContractSourceError(_HEADER_ERROR)
            labels = header[:-1].split("\t")
            expected = Counter(selected_columns)
            source_fields = dict(zip(_REGISTER_FIELDS, selected_columns, strict=True))
        else:
            tsv = csv.reader(io.StringIO(text, newline=""), delimiter="\t", strict=True)
            labels = next(tsv, ())
            expected = Counter(source["headers"])
            source_fields = source["columns"]
        headers = [_clean(label).casefold().replace("ё", "е") for label in labels]
        counts = Counter(headers)
        bad_headers = counts != expected if native else any(
            counts[label] != count for label, count in expected.items()
        )
        if not headers or "" in counts or bad_headers:
            raise ContractSourceError(_HEADER_ERROR)
        fields = {key: headers.index(label) for key, label in source_fields.items()}
        records = _native_register_rows(lines, fields, cancelled) if native else tsv
        rows, positions = [], {}
        identities = set()
        by_plate = defaultdict(list)
        for values in records:
            if cancelled is not None:
                _check_cancelled(cancelled)
            first = _clean(values[0]) if values else ""
            total = _ROW_TOTAL.fullmatch(first)
            if total and all(not value.strip() for value in values[1:]):
                if total[1].replace(" ", "") != str(len(rows)) or next(records, None) is not None:
                    raise ContractSourceError("Итоговое число заказ-нарядов в выгрузке 1С не подтвердилось.")
                break
            if len(values) != len(headers):
                raise ContractSourceError(_ROW_ERROR)
            row = {key: _clean(values[index]) for key, index in fields.items()}
            vehicle = _VEHICLE.match(row["plate"].upper())
            plate = (validated_plate(vehicle[1]) or "") if vehicle else ""
            if "reason" in row:
                # Keep the existing 512 UTF-16 unit projection and cached PDF identity.
                row["reason"] = row["reason"].encode("utf-16-le")[:1024].decode("utf-16-le", errors="ignore")
            identity_row = {"number": row["number"], "date": row["date"]}
            entry = _candidate(row if plate or native else identity_row, plate)
            invalid_numbers = native and entry is not None and (
                (row["mileage"] and entry.mileage is None) or (row["total"] and entry.total is None)
            )
            if entry is None or invalid_numbers or (
                plate and (len(row.get("mileage", "")) > 16 or len(row.get("works", "")) > 240)
            ):
                raise ContractSourceError("Не подтверждены реквизиты строки выгрузки заказ-нарядов 1С.")
            if native and not plate:
                entry = OrderCandidate(entry.number, entry.date, plate)
            identity = (entry.number, _order_date_key(entry.date))
            key = (plate, entry.number, entry.date)
            if key in positions or (native and identity in identities):
                raise ContractSourceError("В выгрузке общего списка 1С повторяется заказ-наряд.")
            if native:
                identities.add(identity)
            positions[key] = len(rows)
            rows.append(entry)
            if plate:
                by_plate[plate].append(entry)
    except (csv.Error, UnicodeError):
        raise ContractSourceError("Не удалось прочитать текстовую выгрузку заказ-нарядов 1С.") from None

    _verify_visible_rows(source, rows, positions, native=native)
    # A single screen can contain today's orders only. Require independent
    # evidence from the whole document before accepting a retained Today chip.
    if source.get("retainedToday"):
        days = {datetime.strptime(row.date.partition(" ")[0], "%d.%m.%Y").date() for row in rows}
        if len(days) < 2:
            logger.warning("1C register refused: removed Today filter not disproved by document")
            raise ContractSourceError("Выгрузка не подтвердила снятие отбора «Сегодня» в 1С.")
    for plate, orders in by_plate.items():
        if not OrderChoices(tuple(orders), True).complete_for(plate):
            raise ContractSourceError("В выгрузке общего списка 1С не удалось однозначно определить заказ-наряд.")
    logger.info("1C native order register validated (file_rows=%d, indexed_rows=%d, visible_rows=%d)",
                len(rows), sum(map(len, by_plate.values())), len(source["rows"]))
    # The sync worker must also know which documents still exist but cannot
    # be located by plate. Unindexed entries carry only their identity.
    if include_unindexed:
        return CompleteRegister(rows)
    return tuple(order for orders in by_plate.values() for order in orders)


def _verify_visible_rows(source, rows, positions, *, native=False) -> None:
    visible = source["rows"]
    mismatch = ContractSourceError("Выгрузка не совпала с видимыми строками общего списка заказ-нарядов 1С.")
    if not visible:
        if rows or not (source["atStart"] and source["atEnd"]):
            raise mismatch
        return
    first = visible[0]
    start = positions.get((first["plate"], first["number"], first["date"]))
    if (start is None or source["atStart"] != (start == 0)
            or source["atEnd"] != (start + len(visible) == len(rows))):
        raise mismatch
    sample = rows[start:start + len(visible)]
    if len(sample) != len(visible):
        raise mismatch
    for values, entry in zip(visible, sample, strict=True):
        if native:
            values = dict(values, works="")
        expected = _candidate(values, values["plate"])
        if expected != entry:
            raise mismatch
        if not entry.plate:
            continue
        reason, expected_reason = entry.reason, expected.reason
        if native and expected_reason is not None:
            reason, expected_reason = _clean(reason or ""), _clean(expected_reason)
        if reason != expected_reason or (values.get("vinObserved", True) and expected.vin != entry.vin):
            raise mismatch


class _StaleToday(OneCReadError):
    """Only a leftover from before this read can request a fresh list."""


def _clear_bot_search(page, field, cancelled, attempt=None) -> None:
    value = field.input_value()
    if not value:
        return
    if attempt is None:
        if not field.evaluate("f => f[Symbol.for('zakaz.orderListRead')]?.plate === f.value"):
            raise OneCReadError("Для полной сверки откройте список заказ-нарядов без поиска.")
        return _clear_repeated_search(page, field, value, cancelled)
    search = field.element_handle(timeout=3500)
    try:
        _clear_repeated_search(page, search, value, cancelled, guarded=True, register_clear=attempt)
    finally:
        search.dispose()


def _read_source(page, field, cancelled, attempt):
    deadline = time.monotonic() + 15
    previous, changed_at = None, 0.0
    while time.monotonic() < deadline:
        _check_cancelled(cancelled)
        current = _scan(field, "", "register", attempt=attempt)
        if current["state"] == "filtered":
            logger.warning("1C register refused: %s", "search" if current["search"] else "visible filter")
            reason = "поиск" if current["search"] else "видимый отбор"
            raise OneCReadError(f"В общем списке заказ-нарядов 1С остался {reason}.")
        if current.get("hiddenFilters") and not current.get("retainedToday"):
            error = _StaleToday if current.get("staleToday") else OneCReadError
            with _at_register_stage("hidden_filter"):
                raise error("В списке заказ-нарядов 1С остался неподтверждённый скрытый отбор.")
        # Give 1C time to detach the chip instead of exporting mid-transition.
        stable_for = 1.0 if current.get("retainedToday") else 0.15
        if current != previous:
            previous, changed_at = current, time.monotonic()
        elif current["state"] == "rows" and current["complete"] and time.monotonic() - changed_at >= stable_for:
            return current
        elif current["state"] in ("rows", "unsupported", "partial") and time.monotonic() - changed_at >= 1:
            break
        page.wait_for_timeout(100)
    raise OneCReadError("Не удалось подтвердить исходный общий список заказ-нарядов 1С.")


def export_order_journal(page, source, cancelled, *, base, check_source, validate,
                         native_format=None, native_caption=None):
    """One native seven-column export for Alpha, Beta and Gamma."""
    with _at_register_stage("columns"):
        selected = _selected_register_columns(source)
    with _at_register_stage("output"):
        return export_native_text(
            page, base=base, title=source["title"], prefix=source["prefix"], check_source=check_source,
            validate=lambda text: validate(text, selected), cancelled=cancelled, selected_columns=selected,
            column_headers=tuple(source["headers"]), native_format=native_format, native_caption=native_caption,
        )


def order_register(page, launcher, cancelled, *, base: str = "Alpha", native_format=None,
                   native_caption=None, include_unindexed=False) -> tuple[OrderCandidate, ...]:
    _check_cancelled(cancelled)
    with _at_register_stage("modal"):
        if any(frame.locator("#modalSurface:visible").count() for frame in page.frames
               if launcher.allowed_url(frame.url)):
            raise OneCReadError("Закройте дополнительное окно 1С перед выгрузкой общего списка заказ-нарядов.")
    with _at_register_stage("navigation"):
        attempt = uuid4().hex
        field = _list_field(page, launcher, cancelled, verify_filter_refresh=True, register_attempt=attempt)
    with _at_register_stage("clear_search"):
        _clear_bot_search(page, field, cancelled, attempt)
    try:
        with _at_register_stage("source"):
            source = _read_source(page, field, cancelled, attempt)
    except _StaleToday:
        if base != "Alpha":
            raise
        # A previous removal never authorizes export. Start once more in a
        # different, verified native list and apply all normal checks again.
        with _at_register_stage("reopen_today"):
            logger.info("1C Alpha register: stale hidden Today; checking for safe reopen")
            next_attempt = uuid4().hex
            field = reopen_order_list(page, field, launcher, cancelled, attempt, next_attempt)
            attempt = next_attempt
        with _at_register_stage("source"):
            source = _read_source(page, field, cancelled, attempt)

    def check_source() -> None:
        with _at_register_stage("source"):
            if _scan(field, "", "register", attempt=attempt) != source:
                raise ContractSourceError("Исходный список заказ-нарядов 1С изменился во время выгрузки.")

    def validate(text: str, selected_columns: tuple[str, ...]) -> tuple[OrderCandidate, ...]:
        with _at_register_stage("parse"):
            return _parse_register(text, source, cancelled, selected_columns=selected_columns,
                                   include_unindexed=include_unindexed)

    try:
        return export_order_journal(
            page, source, cancelled, base=base, check_source=check_source, validate=validate,
            native_format=native_format, native_caption=native_caption,
        )
    except ContractSourceError as error:
        failure = OneCReadError(str(error))
        failure.register_stage = register_failure_stage(error)
        raise failure from None
