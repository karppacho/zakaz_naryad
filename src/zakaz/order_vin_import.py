"""Fill missing VINs on existing orders from a dated Alpha list export."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from pathlib import Path

from sqlalchemy import bindparam, inspect, select, tuple_, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from zakaz.catalog import HistorySnapshot
from zakaz.fill_jobs import lock_sqlite_writer
from zakaz.fleet_store import HistoryStore
from zakaz.one_c_search import validated_plate
from zakaz.order_vin import normalize_order_vin
from zakaz.order_vin_queue import _checked_print
from zakaz.order_vin_sync import backfill_cached_order_vins
from zakaz.storage import FleetOrderRow


class OrderVinImportError(Exception):
    """A safe diagnostic for the command-line import."""


@dataclass
class OrderVinImportStats:
    """Counts by XLS row. unverified_pdf retains missing VINs until their print can be verified."""

    total_rows: int
    added: int = 0
    already_present: int = 0
    conflicts: int = 0
    unverified_pdf: int = 0
    unmatched: int = 0
    ambiguous: int = 0
    invalid_key: int = 0
    invalid_vin: int = 0


_STAMP = re.compile(r"(\d{2}\.\d{2}\.\d{4})\s+(\d{1,2}:\d{2})(:\d{2})?", re.ASCII)


def _order_key(plate: str, number: str, stamp: str) -> tuple[str, str, str] | None:
    plate = validated_plate(plate)
    number = number.strip()
    parts = _STAMP.fullmatch(stamp.strip())
    if not plate or not number or len(number) > 40 or not parts:
        return None
    day, time, seconds = parts.groups()
    fmt = "%d.%m.%Y %H:%M:%S" if seconds else "%d.%m.%Y %H:%M"
    try:
        measured = datetime.strptime(f"{day} {time}{seconds or ''}", fmt)
    except ValueError:
        return None
    # A displayed minute does not prove the document was registered at second zero.
    return plate, number, measured.isoformat(timespec="seconds" if seconds else "minutes")


async def import_order_vins(
    sessions: async_sessionmaker[AsyncSession], snapshot: HistorySnapshot,
) -> OrderVinImportStats:
    """Join on full plate, exact document number and timestamp with the same precision."""
    stats = OrderVinImportStats(total_rows=len(snapshot.entries))
    groups = defaultdict(list)
    for entry in snapshot.entries:
        key = _order_key(entry.plate, entry.number, entry.document_date)
        if key is None:
            stats.invalid_key += 1
        else:
            groups[key].append(normalize_order_vin(entry.vin))

    source = {}
    for key, vins in groups.items():
        if len(vins) > 1:
            stats.ambiguous += len(vins)
        elif vins[0] is None:
            stats.invalid_vin += 1
        else:
            source[key] = vins[0]
    if source:
        legacy = await _fill_or_defer(sessions, source, stats, defer_prints=True)
        if legacy:
            # Release writer locks during PDF verification, then check fresh row identities and evidence.
            await backfill_cached_order_vins(HistoryStore(sessions), keys=legacy)
            await _fill_or_defer(sessions, source, stats, defer_prints=False)
    return stats


def _unchecked_pdf(row) -> bool:
    return row.has_pdf and not _checked_print(row.print_marker, row.document_at)


async def _fill_or_defer(sessions, source, stats, *, defer_prints) -> list[tuple[str, str, str]]:
    numbers_by_plate = defaultdict(set)
    for plate, number, _ in source:
        numbers_by_plate[plate].add(number)
    table = FleetOrderRow.__table__
    columns = table.c
    async with sessions.begin() as session:
        await lock_sqlite_writer(session)
        # Historical plate spellings may differ from the current normalized registration.
        spellings = await session.scalars(select(columns.plate).distinct())
        pairs = sorted((raw, number) for raw in spellings
                       for number in numbers_by_plate.get(validated_plate(raw), ()))
        matched = defaultdict(list)
        for batch in batched(pairs, 350):
            stmt = (select(columns.plate, columns.number, columns.order_date, columns.vin, columns.vin_conflict,
                           columns.pdf.is_not(None).label("has_pdf"), columns.document_at,
                           columns.snapshot["_vin_pdf_checked_at"].as_string().label("print_marker"))
                    .where(tuple_(columns.plate, columns.number).in_(batch))
                    .order_by(columns.plate, columns.number, columns.order_date).with_for_update())
            for row in await session.execute(stmt):
                key = _order_key(row.plate, row.number, row.order_date)
                if key in source:
                    matched[key].append(row)

        if defer_prints:
            unique_rows = (rows[0] for rows in matched.values() if len(rows) == 1)
            legacy = [(row.plate, row.number, row.order_date) for row in unique_rows
                      if row.vin is None and not row.vin_conflict and _unchecked_pdf(row)]
            if legacy:
                return legacy

        pending = []
        for key, vin in source.items():
            rows = matched.get(key, [])
            if not rows:
                stats.unmatched += 1
            elif len(rows) != 1:
                stats.ambiguous += 1
            elif rows[0].vin_conflict:
                stats.conflicts += 1
            elif rows[0].vin is None and _unchecked_pdf(rows[0]):
                stats.unverified_pdf += 1
            elif rows[0].vin is None:
                row = rows[0]
                pending.append(dict(src_plate=row.plate, src_number=row.number, src_date=row.order_date, src_vin=vin))
            elif normalize_order_vin(rows[0].vin) == vin:
                stats.already_present += 1
            else:
                stats.conflicts += 1
        if pending:
            stmt = (update(table)
                    .where(columns.plate == bindparam("src_plate"), columns.number == bindparam("src_number"),
                           columns.order_date == bindparam("src_date"), columns.vin.is_(None),
                           columns.vin_conflict.is_(False))
                    .values(vin=bindparam("src_vin")))
            result = await session.execute(stmt, pending)
            if result.rowcount >= 0 and result.rowcount != len(pending):
                raise OrderVinImportError("Журнал изменился во время записи VIN. Повторите импорт.")
            stats.added = len(pending)
    return []


async def import_configured_order_vins(
    snapshot: HistorySnapshot, *, database: Path | None, configured_url: str | None,
) -> OrderVinImportStats | None:
    """A standalone snapshot import can run before the local register is initialized."""
    if database is not None:
        url = URL.create("sqlite+aiosqlite", database=str(database.resolve(strict=True)))
    elif not configured_url:
        return None
    else:
        url = make_url(configured_url)
    sqlite = url.get_backend_name() == "sqlite"
    if sqlite:
        if not Path(url.database or "").is_file():
            return None
        if url.drivername == "sqlite":
            url = url.set(drivername="sqlite+aiosqlite")
    engine = create_async_engine(url, connect_args={"timeout": 30} if sqlite else {})
    try:
        def register_columns(connection):
            schema = inspect(connection)
            if not schema.has_table("fleet_orders"):
                return set()
            return {column["name"] for column in schema.get_columns("fleet_orders")}

        async with engine.connect() as connection:
            columns = await connection.run_sync(register_columns)
        if not columns:
            return None
        if not {"vin", "vin_conflict"} <= columns:
            raise OrderVinImportError("Для импорта VIN примените миграции к базе журнала заказ-нарядов.")
        return await import_order_vins(async_sessionmaker(engine, expire_on_commit=False), snapshot)
    finally:
        await engine.dispose()
