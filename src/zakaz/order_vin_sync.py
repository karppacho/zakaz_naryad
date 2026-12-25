"""Enrich repair orders from their own saved documents and the official 1C register."""

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from sqlalchemy import and_, or_, select, tuple_, update

from zakaz.catalog import HistorySnapshot, import_history
from zakaz.fill_jobs import lock_sqlite_writer
from zakaz.one_c_pdf import _verify_pdf
from zakaz.one_c_search import OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot
from zakaz.order_vehicle_match import revoke_dependent_order_matches
from zakaz.order_vin import document_vin_candidates, normalize_order_vin
from zakaz.service import aware
from zakaz.storage import FleetOrderRow, VehicleHistoryRow

if TYPE_CHECKING:
    from zakaz.fleet_store import HistoryStore

logger = logging.getLogger(__name__)
_ORDER = TypeAdapter(OrderCandidate)


@dataclass
class CachedVinStats:
    checked: int = 0
    added: int = 0
    conflicts: int = 0
    unreadable: int = 0


def cached_document_vins(key, summary, raw_snapshot, pdf):
    order = _ORDER.validate_json(summary)
    if key != (order.plate, order.number, order.date):
        raise ValueError("Order identity differs from its index")
    snapshot = OneCSnapshot.model_validate(raw_snapshot)
    if not order.matches_snapshot(snapshot):
        raise ValueError("Snapshot belongs to a different order")
    if pdf is None and not snapshot.source_identity_verified:
        return set()
    return document_vin_candidates(snapshot, _verify_pdf(pdf, order) if pdf is not None else None)


async def backfill_cached_order_vins(
    store: "HistoryStore", *, keys: Collection[tuple[str, str, str]] | None = None,
) -> CachedVinStats:
    table = FleetOrderRow
    stats = CachedVinStats()
    pk = (table.plate, table.number, table.order_date)
    pending = select(*pk).where(
        table.vin_conflict.is_(False), table.snapshot.is_not(None),
        or_(table.vin.is_(None), and_(table.pdf.is_not(None), table.snapshot["_vin_pdf_checked_at"].as_string().is_(None))),
    )
    async with store.sessions() as session:
        if keys is None:
            pending_keys = (await session.execute(pending)).all()
        else:
            pending_keys = []
            for batch in batched(set(keys), 200):
                pending_keys.extend((await session.execute(pending.where(tuple_(*pk).in_(batch)))).all())
    for key in pending_keys:
        identity = (table.plate == key[0], table.number == key[1], table.order_date == key[2],
                    table.vin_conflict.is_(False))
        async with store.sessions() as session:
            row = (await session.execute(select(table.summary, table.snapshot, table.pdf, table.document_at, table.vin)
                                         .where(*identity))).one_or_none()
        if row is None:
            continue
        stats.checked += 1
        try:
            vins = await asyncio.to_thread(cached_document_vins, tuple(key), row.summary, row.snapshot, row.pdf)
        except ValueError:
            stats.unreadable += 1
            continue
        if known := normalize_order_vin(row.vin):
            vins.add(known)
        changes = {}
        if row.pdf is not None and row.document_at is not None:
            stamp = aware(row.document_at).isoformat()
            if row.snapshot.get("_vin_pdf_checked_at") != stamp:
                changes["snapshot"] = {**row.snapshot, "_vin_pdf_checked_at": stamp}
        if len(vins) > 1:
            changes.update(vin=None, vin_conflict=True, vehicle_code=None, vehicle_match_evidence=None)
        elif len(vins) == 1 and row.vin is None:
            changes["vin"] = vins.pop()
        if not changes:
            continue
        async with store.sessions.begin() as session:
            if changes.get("vin_conflict"):
                await lock_sqlite_writer(session)
                await session.scalar(select(VehicleHistoryRow.plate).where(VehicleHistoryRow.plate == key[0]).with_for_update())
            saved = await session.execute(update(table).where(
                *identity, table.summary == row.summary, table.document_at == row.document_at, table.vin == row.vin,
            ).values(**changes))
            if changes.get("vin_conflict"):
                stats.conflicts += saved.rowcount
                if saved.rowcount:
                    await revoke_dependent_order_matches(session, [tuple(key)])
            elif changes.get("vin"):
                stats.added += saved.rowcount
    return stats


def _read_register(path: Path) -> HistorySnapshot:
    if path.suffix.lower() == ".xls":
        return import_history(path)
    return HistorySnapshot.model_validate_json(path.read_bytes())


async def order_vin_sync_loop(store: "HistoryStore", source: Path, *, sleep=asyncio.sleep) -> None:
    from zakaz.order_vin_import import import_order_vins

    cached_done = False
    last_import = None
    while True:
        try:
            if not cached_done:
                stats = await backfill_cached_order_vins(store)
                logger.info("Cached order VINs: checked=%d added=%d conflicts=%d unreadable=%d",
                            stats.checked, stats.added, stats.conflicts, stats.unreadable)
                cached_done = True
            if source.is_file():
                stat = source.stat()
                stamp = (stat.st_mtime_ns, stat.st_size, await store.register_time())
                if stamp != last_import:
                    snapshot = await asyncio.to_thread(_read_register, source)
                    result = await import_order_vins(store.sessions, snapshot)
                    logger.info("Order register VINs: added=%d present=%d conflicts=%d unmatched=%d ambiguous=%d",
                                result.added, result.already_present, result.conflicts, result.unmatched, result.ambiguous)
                    last_import = stamp
        except Exception as exc:
            logger.warning("Order VIN sync will retry (%s)", type(exc).__name__)
        await sleep(15 * 60)
