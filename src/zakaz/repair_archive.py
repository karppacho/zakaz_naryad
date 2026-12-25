"""Resolve evidence from immutable originals for the repair report, without editing the archive."""

import asyncio
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from zakaz import repair_attachment_plate, vehicle_attachment_parse
from zakaz.repair_merge import ArchiveRepair
from zakaz.vehicle_attachments import AttachmentBlobRow, AttachmentParse

if TYPE_CHECKING:
    from zakaz.fleet_store import HistoryStore


_RECOVERED = (vehicle_attachment_parse.RECOVERED_WORK_GRID, vehicle_attachment_parse.RECOVERED_RECEIPT)


def _retry_pdf(order: ArchiveRepair) -> bool:
    return order.status in {"unreadable", "partial"} and order.filename.casefold().endswith(".pdf")


def _checked_parse(order: ArchiveRepair, parsed: AttachmentParse) -> ArchiveRepair:
    """Only newly supported layouts may supply missing fields, never overwrite contrary evidence."""
    if parsed.status != "parsed" or not (parsed.detail or "").startswith(_RECOVERED):
        return order
    if any(old is not None and old != new for old, new in (
        (order.number, parsed.order_number), (order.day, parsed.order_date), (order.total, parsed.total)
    )) or (order.lines and order.lines != parsed.lines):
        return order
    works = tuple(dict.fromkeys(line.name for line in parsed.lines if line.kind == "work"))
    detail = parsed.detail or ""
    if "предварительн" in (order.detail or "").casefold():
        detail += " Предварительный заказ-наряд."
    return replace(order, status=parsed.status, number=parsed.order_number, day=parsed.order_date,
                   total=parsed.total, detail=detail, lines=parsed.lines, works=works)


def _resolve(group: list[ArchiveRepair], content: bytes | None) -> list[ArchiveRepair]:
    first = group[0]
    if not content or sha256(content).hexdigest() != first.sha:
        return [replace(order, plate_verified=False) for order in group]
    parsed = None
    if content.startswith(b"%PDF-") and any(_retry_pdf(order) for order in group):
        parsed = vehicle_attachment_parse.parse_attachment("order.pdf", content, allow_ocr=False)
    if parsed:
        group = [_checked_parse(order, parsed) for order in group]
    if len({r.vehicle for r in group}) == 1 and not (group[0].detail or "").startswith(_RECOVERED):
        return group
    header = repair_attachment_plate.read_attachment_header(content)
    result = []
    for order in group:
        detail = order.detail
        if header.preliminary and "предварительн" not in (detail or "").casefold():
            detail = ((detail or "") + " Предварительный заказ-наряд.").strip()
        result.append(replace(order, detail=detail, plate_verified=order.vehicle == header.plate))
    return result


async def resolve_archive_originals(store: "HistoryStore", archive: list[ArchiveRepair]) -> list[ArchiveRepair]:
    """Read only contested blobs by hash, not a second selection of possibly newer card revisions."""
    indices = defaultdict(list)
    for i, order in enumerate(archive):
        indices[order.sha].append(i)
    result = archive.copy()
    blob = AttachmentBlobRow
    for digest, positions in indices.items():
        group = [archive[i] for i in positions]
        if (len({r.vehicle for r in group}) == 1
                and not any(_retry_pdf(r) or (r.detail or "").startswith(_RECOVERED) for r in group)):
            continue
        # A joined line query would materialize duplicate copies of large PDF/DOCX data.
        query = select(blob.content).where(blob.sha256 == digest, blob.size_bytes <= 64 * 1024 * 1024,
                                           blob.size_bytes == func.length(blob.content))
        async with store.sessions() as session:
            content = await session.scalar(query)
        resolved = await asyncio.to_thread(_resolve, group, content)
        for i, order in zip(positions, resolved, strict=True):
            result[i] = order
    return result
