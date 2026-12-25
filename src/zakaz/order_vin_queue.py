"""Select the latest older Alpha order for registrations shared by several cards."""

from collections.abc import Iterable
from datetime import UTC, date, datetime
from itertools import groupby
from operator import itemgetter

from pydantic import TypeAdapter
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.one_c_search import OrderCandidate
from zakaz.order_vin import normalize_order_vin
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    ServiceMeta,
)

_CANDIDATE = TypeAdapter(OrderCandidate)


def _latest_key(plate: str, headers: Iterable, before: date) -> tuple[str, str, str] | None:
    last_day = date.min
    last_day_orders = []
    for _, number, raw in headers:
        try:
            when, _ = OrderCandidate(number, raw, plate).sort_key()
        except ValueError:
            return None  # An undated order could itself be the latest.
        if when.date() >= before:
            return None
        if when.date() > last_day:
            last_day, last_day_orders = when.date(), []
        if when.date() == last_day:
            last_day_orders.append((when, number, raw))
    if len(last_day_orders) > 1 and any(" " not in raw for _, _, raw in last_day_orders):
        return None  # The register provides only a date for one of the competing orders.
    last_time = max(when for when, _, _ in last_day_orders)
    winners = [(plate, number, raw) for when, number, raw in last_day_orders if when == last_time]
    return winners[0] if len(winners) == 1 else None


def _checked_print(marker: str | None, document_at: datetime | None) -> bool:
    if not marker or document_at is None:
        return False
    try:
        checked = datetime.fromisoformat(marker)
    except (TypeError, ValueError):
        return False
    return checked == (document_at if document_at.tzinfo else document_at.replace(tzinfo=UTC))


async def latest_old_orders_without_vin(
    sessions: async_sessionmaker[AsyncSession], before: date, *, plate: str | None = None,
) -> list[OrderCandidate]:
    """Evaluate VIN and print availability *after* selecting the latest of all the plate's orders."""
    fleet = CurrentFleetVehicleRow
    confirmed = select(ServiceMeta.key).where(ServiceMeta.key == CURRENT_FLEET_CATALOGUE).exists()
    duplicates = (select(fleet.plate).where(confirmed, fleet.plate.is_not(None))
                  .group_by(fleet.plate).having(func.count() > 1))
    columns = FleetOrderRow.plate, FleetOrderRow.number, FleetOrderRow.order_date
    query = select(*columns).where(FleetOrderRow.plate.in_(duplicates)).order_by(FleetOrderRow.plate)
    if plate is not None:
        query = query.where(FleetOrderRow.plate == plate)
    orders = []
    async with sessions() as session:
        headers = await session.execute(query)
        keys = [key for vehicle, group in groupby(headers, itemgetter(0))
                if (key := _latest_key(vehicle, group, before))]
        for offset in range(0, len(keys), 200):
            # Fetch summaries only for winners and never load the PDF bytes.
            rows = await session.execute(select(
                FleetOrderRow.summary, FleetOrderRow.vin, FleetOrderRow.document_at,
                FleetOrderRow.snapshot["_vin_pdf_checked_at"].as_string(),
            ).where(tuple_(*columns).in_(keys[offset:offset + 200]),
                    FleetOrderRow.vin_conflict.is_(False), FleetOrderRow.pdf.is_(None)))
            for summary, vin, stamp, marker in rows:
                if not normalize_order_vin(vin) and not _checked_print(marker, stamp):
                    orders.append(_CANDIDATE.validate_json(summary))
    return sorted(orders, key=lambda order: (order.sort_key(), order.plate), reverse=True)
