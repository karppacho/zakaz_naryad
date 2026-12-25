"""Build the repair report from the verified 1C register and vehicle-card files."""

from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from typing import TYPE_CHECKING

from sqlalchemy import and_, distinct, func, or_, select, true

from zakaz.fleet_store import (
    _CANDIDATE,
    _MERGED,
    _REGISTER,
    _REGISTER_ATTEMPT,
    _REGISTER_PARTIAL,
)
from zakaz.repair_archive import resolve_archive_originals
from zakaz.repair_merge import ArchiveRepair, RegisterRepair, RepairCounts, RepairRow, merge_archive
from zakaz.service import aware
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    ServiceMeta,
)
from zakaz.vehicle_attachments import (
    AttachmentBlobRow,
    AttachmentLine,
    AttachmentLineRow,
    AttachmentRow,
    _current,
)

if TYPE_CHECKING:
    from zakaz.fleet_store import HistoryStore


@dataclass(frozen=True)
class RepairExport:
    checked_at: datetime
    rows: tuple[RepairRow, ...]
    stats: RepairCounts = field(default_factory=RepairCounts, compare=False)
    register: tuple[RegisterRepair, ...] = field(default=(), compare=False, repr=False)


def _models_by_plate():
    fleet = CurrentFleetVehicleRow
    model = func.trim(fleet.model)
    confirmed = select(ServiceMeta.key).where(ServiceMeta.key == CURRENT_FLEET_CATALOGUE).exists()
    return (select(fleet.plate, func.min(model).label("model"))
            .where(confirmed, fleet.plate.is_not(None), model != "")
            .group_by(fleet.plate).having(func.count(distinct(model)) == 1).subquery())


def _read_register(rows) -> tuple[RegisterRepair, ...]:
    orders = []
    for row in rows:
        if row.summary is None:
            continue
        original = _CANDIDATE.validate_json(row.summary)
        when, _ = original.sort_key()
        order = RegisterRepair(when, original.number, original.plate, row.model or "", original.reason or "", original.total)
        orders.append((order, original.date))
    orders.sort(key=lambda r: (r[0].when, r[0].number, r[0].plate, r[1]), reverse=True)
    return tuple(order for order, _ in orders)


async def read_register_for_comparison(store: "HistoryStore") -> tuple[RegisterRepair, ...]:
    """Unverified candidate. Its five columns must match an independently verified publication."""
    models = _models_by_plate()
    query = (select(FleetOrderRow.summary, models.c.model).select_from(FleetOrderRow)
             .outerjoin(models, models.c.plate == FleetOrderRow.plate))
    async with store.sessions() as session:
        return _read_register((await session.execute(query)).all())


async def load_archive_repair_export(store: "HistoryStore", *, register: tuple[RegisterRepair, ...],
                                     checked_at: datetime) -> RepairExport:
    """Overlay current archive revisions on an explicitly verified, immutable register."""
    a, b, line = AttachmentRow, AttachmentBlobRow, AttachmentLineRow
    fleet = CurrentFleetVehicleRow
    confirmed = select(ServiceMeta.key).where(ServiceMeta.key == CURRENT_FLEET_CATALOGUE).exists()
    # Current catalogue codes omit the spaces used in file-card exports. Keep
    # stored attachment keys unchanged, including for cars no longer in the fleet.
    code = func.replace(func.replace(func.replace(a.vehicle_code, " ", ""), "\u00a0", ""), "\u202f", "")
    # One statement selects the current file revision, its parsed fields and the
    # corresponding lines. Concurrent recognition cannot mix two parse versions.
    columns = (a.vehicle_code, a.source_id, a.sha256.label("sha"), a.registration,
               fleet.model, a.filename, b.parse_status.label("status"), b.order_number.label("number"),
               b.order_date.label("day"), b.total, b.detail,
               line.kind, line.name, line.quantity, line.unit, line.price, line.amount, line.article, line.section)
    query = (select(*columns).select_from(a).join(b, b.sha256 == a.sha256)
             .outerjoin(fleet, and_(fleet.code == code, confirmed))
             .outerjoin(line, line.sha256 == b.sha256)
             .where(_current()).order_by(a.vehicle_code, a.source_id, line.ordinal))
    async with store.sessions() as session:
        raw = (await session.execute(query)).all()
    archive = []
    for _, grouped in groupby(raw, lambda r: (r.vehicle_code, r.source_id)):
        entries = list(grouped)
        first = entries[0]
        works = dict.fromkeys(r.name for r in entries if r.kind == "work")
        lines = tuple(AttachmentLine(r.kind, r.name, r.quantity, r.unit, r.price, r.amount, r.article, r.section)
                      for r in entries if r.kind)
        archive.append(ArchiveRepair(first.vehicle_code, first.source_id, first.sha, first.registration or "",
                                     first.model or "", first.filename, first.status, first.number, first.day,
                                     first.total, first.detail, tuple(works), lines))
    archive = await resolve_archive_originals(store, archive)
    rows, counts = merge_archive(register, archive)
    return RepairExport(checked_at, rows, counts, register)


async def load_repair_export(store: "HistoryStore", *, since: datetime) -> RepairExport | None:
    """Return repairs only after a complete, fresh register and fleet check."""
    register = select(ServiceMeta.value).where(ServiceMeta.key == _REGISTER).subquery()
    attempt = select(ServiceMeta.value).where(ServiceMeta.key == _REGISTER_ATTEMPT).scalar_subquery()
    catalogue = select(ServiceMeta.value).where(ServiceMeta.key == CURRENT_FLEET_CATALOGUE).scalar_subquery()
    partial = select(ServiceMeta.key).where(or_(ServiceMeta.key == _REGISTER_PARTIAL,
                                              ServiceMeta.key.startswith(_MERGED, autoescape=True))).exists()
    models = _models_by_plate()
    has_archive = select(AttachmentRow.source_id).exists().label("has_archive")
    # The same statement verifies the source markers and collects the complete register.
    query = (select(register.c.value, catalogue.label("catalogue"), FleetOrderRow.summary, models.c.model, has_archive)
             .select_from(register).outerjoin(FleetOrderRow, true())
             .outerjoin(models, models.c.plate == FleetOrderRow.plate)
             .where(register.c.value == attempt, catalogue.is_not(None), ~partial))
    async with store.sessions() as session:
        records = (await session.execute(query)).all()
    if not records:
        return None
    checked = aware(datetime.fromisoformat(records[0].value))
    fleet_checked = aware(datetime.fromisoformat(records[0].catalogue))
    if not aware(since) <= fleet_checked <= checked:
        return None
    orders = _read_register(records)
    if not records[0].has_archive:
        return RepairExport(checked, tuple(order.row for order in orders), register=orders)
    return await load_archive_repair_export(store, register=orders, checked_at=checked)
