"""Local-only equivalent of the five-column repair sheet. Never publishes to Google."""

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook, load_workbook
from pydantic import AwareDatetime, BaseModel, ConfigDict, NonNegativeInt

from zakaz.base_export import ExportError, ExportStore, Period, RegisterSnapshot, ReportPublication
from zakaz.google_sheets import _HEADERS, _TITLE
from zakaz.oil_store import card_code
from zakaz.one_c_search import FleetVehicle, validated_plate
from zakaz.repair_export import RepairExport
from zakaz.repair_merge import ArchiveRepair, RegisterRepair, merge_archive


@dataclass(frozen=True)
class ReportSource[T]:
    """One independently verified batch; its base applies to all records in this batch."""

    base: str
    checked_at: datetime
    complete: bool
    rows: tuple[T, ...]
    period: Period | None = None  # Required for a verified archive, even an empty one.


@dataclass(frozen=True)
class LocalReport:
    path: Path
    snapshot: RegisterSnapshot
    export: RepairExport


class ReportControls(BaseModel):
    """Non-personal evidence from the source-to-workbook check, committed with the attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    register_id: str
    register_sha256: str
    workbook_sha256: str
    fleet_at: AwareDatetime
    archive_at: AwareDatetime
    archive_period: Period | None
    cars: NonNegativeInt
    unmatched: NonNegativeInt
    archive_unmatched: NonNegativeInt
    archive: NonNegativeInt
    duplicates: NonNegativeInt
    matched: NonNegativeInt
    filled: NonNegativeInt
    review: NonNegativeInt
    rows: NonNegativeInt
    zero: NonNegativeInt
    blank: NonNegativeInt
    amount: Decimal


def _build(snapshot: RegisterSnapshot, fleet: tuple[FleetVehicle, ...],
           archive: tuple[ArchiveRepair, ...]) -> RepairExport:
    models = defaultdict(set)
    for car in fleet:
        if (plate := validated_plate(car.registration)) and car.model.strip():
            models[plate].add(car.model.strip())
    unique = {plate: next(iter(names)) for plate, names in models.items() if len(names) == 1}
    orders = []
    unindexed = 0
    note = "требуется подтвердить госномер"
    for row in snapshot.rows:
        when, number = row.sort_key()
        reason, total = row.reason or "", row.total
        if not row.plate:
            # Native parsing deliberately retains only number/date for unindexed entries.
            # Do not silently drop one or invent a cost, a car or a PDF target.
            reason, total = f"№{number} · На сверку — {note}", None
            unindexed += 1
        orders.append(RegisterRepair(when, number, row.plate, unique.get(row.plate, ""), reason, total))
    register = tuple(sorted(orders, key=lambda row: (row.when, row.number, row.plate), reverse=True))
    rows, counts = merge_archive(register, list(archive))
    if unindexed:
        counts.review_rows += unindexed
        counts.review_reasons[note] = counts.review_reasons.get(note, 0) + unindexed
    return RepairExport(snapshot.checked_at, rows, counts, register)


def _description(snapshot: RegisterSnapshot, fleet_time: datetime, archive_time: datetime) -> str:
    return json.dumps({
        "period": [snapshot.period.first.isoformat(), snapshot.period.last.isoformat()],
        "register": snapshot.checked_at.isoformat(),
        "fleet": fleet_time.isoformat(),
        "archive": archive_time.isoformat(),
    })


def _workbook(report: LocalReport, fleet_time: datetime, archive_time: datetime) -> bytes:
    book = Workbook()
    snapshot = report.snapshot
    book.properties.subject = snapshot.base
    book.properties.identifier = snapshot.attempt_id
    book.properties.description = _description(snapshot, fleet_time, archive_time)
    sheet = book.active
    sheet.title = _TITLE
    sheet.append(_HEADERS)
    for index, row in enumerate(report.export.rows, 2):
        # 1C text is data even when it begins with "=" or looks like an Excel error.
        for column, value in enumerate(row, 1):
            cell = sheet.cell(index, column, value)
            if isinstance(value, str):
                cell.data_type = "s"
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def _check_workbook(data: bytes, report: LocalReport, fleet_time: datetime, archive_time: datetime):
    """Check all five cells of every serialized row before replacing the previous book."""
    snapshot, expected = report.snapshot, report.export.rows
    book = load_workbook(BytesIO(data), read_only=True, data_only=False)
    try:
        sheet = book.active
        meta = book.properties
        if (meta.subject != snapshot.base or meta.identifier != snapshot.attempt_id
                or meta.description != _description(snapshot, fleet_time, archive_time)
                or book.sheetnames != [_TITLE] or sheet.max_column != 5 or sheet.max_row != len(expected) + 1):
            raise ExportError("workbook")
        rows = sheet.iter_rows()
        if tuple(cell.value for cell in next(rows)) != _HEADERS:
            raise ExportError("workbook")
        for cells, target in zip(rows, expected, strict=True):
            day, plate, model, reason, amount = (c.value for c in cells)
            if (any(c.data_type in {"f", "e"} for c in cells)
                    or any(v is not None and not isinstance(v, str) for v in (plate, model, reason))
                    or day is not None and (not isinstance(day, datetime) or day.time() != time.min)
                    or amount is not None and type(amount) not in (int, float)):
                raise ExportError("workbook")
            actual = (day.date() if day else None, plate or "", model or "", reason or "",
                      Decimal(str(amount)) if amount is not None else None)
            if actual != target:
                raise ExportError("workbook")
    finally:
        book.close()


def _check_register_projection(snapshot: RegisterSnapshot, export: RepairExport) -> None:
    """Within each day, journal rows precede attachments; only blank amounts may be filled."""
    first_by_day = {}
    for index, row in enumerate(export.rows):
        first_by_day.setdefault(row[0], index)
    filled = 0
    orders = sorted(snapshot.rows, key=lambda row: (*row.sort_key(), row.plate), reverse=True)
    for order, entry in zip(orders, export.register, strict=True):
        day = order.sort_key()[0].date()
        index = first_by_day.get(day, len(export.rows))
        if index >= len(export.rows) or (entry.when, entry.number, entry.plate) != (*order.sort_key(), order.plate):
            raise ExportError("coverage")
        first_by_day[day] += 1
        actual = export.rows[index]
        if (actual[:4] != entry.row[:4] or order.plate and entry.reason != (order.reason or "")
                or not order.plate and actual[4] is not None
                or order.total is not None and actual[4] != order.total):
            raise ExportError("coverage")
        filled += int(order.total is None and actual[4] is not None)
    if filled != export.stats.filled_register_totals:
        raise ExportError("coverage")


def _controls(store, report, data, fleet, archive) -> ReportControls:
    _check_workbook(data, report, fleet.checked_at, archive.checked_at)
    snapshot, export = report.snapshot, report.export
    stats = export.stats
    expected = len(snapshot.rows) + len(archive.rows) - stats.duplicate_attachments - stats.matched_register
    if len(export.register) != len(snapshot.rows) or len(export.rows) != expected:
        raise ExportError("coverage")
    _check_register_projection(snapshot, export)
    plates = Counter(validated_plate(car.registration) for car in fleet.rows)
    by_code = {card_code(car.code): validated_plate(car.registration) for car in fleet.rows}
    archive_unmatched = sum(not (plate := validated_plate(row.registration)) or plates[plate] != 1
                            or by_code.get(card_code(row.vehicle_code)) != plate for row in archive.rows)
    unmatched = sum(not order.plate or plates[order.plate] != 1 or not order.model for order in export.register)
    amounts = [row[4] for row in export.rows if row[4] is not None]
    return ReportControls(
        register_id=snapshot.attempt_id,
        register_sha256=hashlib.sha256((store.directory / "register.json").read_bytes()).hexdigest(),
        workbook_sha256=hashlib.sha256(data).hexdigest(),
        fleet_at=fleet.checked_at, archive_at=archive.checked_at, archive_period=archive.period,
        cars=len(fleet.rows), unmatched=unmatched, archive=len(archive.rows), archive_unmatched=archive_unmatched,
        duplicates=stats.duplicate_attachments, matched=stats.matched_register,
        filled=stats.filled_register_totals, review=stats.review_rows, rows=len(export.rows),
        zero=amounts.count(0), blank=len(export.rows) - len(amounts), amount=sum(amounts, Decimal(0)),
    )


def write_local_report(store: ExportStore, *, period: Period, since: datetime,
                       fleet: ReportSource[FleetVehicle], archive: ReportSource[ArchiveRepair]) -> LocalReport:
    """Replace only this base's local workbook, after a fresh and successful snapshot."""
    publication = ReportPublication()
    with store.attempt("report", report=publication):
        snapshot = store.snapshot(require_current=True)
        now = datetime.now(UTC)
        if (snapshot.period != period or since.utcoffset() is None
                or not since <= snapshot.checked_at <= now):
            raise ExportError("register")
        for source in (fleet, archive):
            if (source.base != store.base or not source.complete or source.checked_at.utcoffset() is None
                    or not since <= source.checked_at <= now):
                raise ExportError("source")
        codes = {card_code(car.code) for car in fleet.rows}
        if not codes or "" in codes or len(codes) != len(fleet.rows):
            raise ExportError("fleet")
        if (archive.period not in (None, period)
                or any(row.day and not period.first <= row.day <= period.last for row in archive.rows)):
            raise ExportError("archive_period")
        export = _build(snapshot, fleet.rows, archive.rows)
        result = LocalReport(store.directory / "repairs.xlsx", snapshot, export)
        data = _workbook(result, fleet.checked_at, archive.checked_at)
        publication.controls = _controls(store, result, data, fleet, archive).model_dump(mode="json")
        publication.workbook = data
        return result
