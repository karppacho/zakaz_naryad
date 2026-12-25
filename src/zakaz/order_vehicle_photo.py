"""Read vehicle and odometer evidence from the local 1C order index."""

import json
import re
from dataclasses import dataclass
from datetime import date
from itertools import groupby

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from zakaz.one_c_search import OrderCandidate, vehicle_display_certificate
from zakaz.onec_snapshot import OneCSnapshot
from zakaz.order_vin import normalize_order_vin
from zakaz.photo_reading import PhotoMileageBasis, PhotoVINHistory
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    CurrentFleetVehicleRow,
    FillJobRow,
    FleetOrderRow,
    FleetVehicleRow,
    ServiceMeta,
)


@dataclass(frozen=True)
class PhotoVehicleEvidence:
    cards: tuple[str, ...]
    vin_plates: frozenset[str]
    plate_vins: frozenset[str]
    disputed: bool
    empty_authoritative_catalogue: bool

    def conflicts(self, plate: str | None, vin: str | None) -> bool:
        return (
            self.disputed or len(self.cards) > 1 or len(self.vin_plates) > 1 or len(self.plate_vins) > 1
            or bool(plate and self.vin_plates and plate not in self.vin_plates)
            or bool(vin and self.plate_vins and vin not in self.plate_vins)
        )


@dataclass(frozen=True)
class EstimatedOrderMarks:
    saved: set[tuple[str, date, str]]
    unknown: set[tuple[str, date, int]]

    def contains(self, plate: str, day: date, number: str, mileage: int | None) -> bool:
        return (plate, day, number) in self.saved or (
            mileage is not None and (plate, day, mileage) in self.unknown
        )


async def estimated_order_marks(session: AsyncSession, plates: set[str] | None, *,
                                base: str = "Alpha") -> EstimatedOrderMarks:
    """Keep bot estimates out of 1C-based mileage, even after the order reaches the register."""
    header = FillJobRow.prepared_plan["header"]
    target = FillJobRow.prepared_plan["target_base"].as_string()
    query = select(FillJobRow.saved_number, header).where(
        FillJobRow.save_key.is_not(None), FillJobRow.prepared_plan["pdf_mileage_adjustment"].as_string().is_not(None),
        or_(target.is_(None), target == base) if base == "Alpha" else target == base,
    )
    if plates is not None:
        query = query.where(header["plate"].as_string().in_(plates))
    marks = EstimatedOrderMarks(saved=set(), unknown=set())
    if base == "Beta":
        # A separately authorized Beta copy retains the original Alpha reservation.
        # Its calculation must not become the basis for the next estimate.
        rows = await session.scalars(select(ServiceMeta.value).where(ServiceMeta.key.startswith("order.estimate.Beta.")))
        for value in rows:
            item = json.loads(value)
            plate = item["plate"]
            if plates is not None and plate not in plates:
                continue
            day = date.fromisoformat(item["date"])
            if number := item.get("number"):
                marks.saved.add((plate, day, number))
            else:
                marks.unknown.add((plate, day, item["mileage"]))
    for number, payload in await session.execute(query):
        try:
            plate, day, mileage = payload["plate"], date.fromisoformat(payload["date"]), payload["mileage"]
        except (KeyError, TypeError, ValueError):
            continue
        if number:
            marks.saved.add((plate, day, number))
        elif type(mileage) is int:
            marks.unknown.add((plate, day, mileage))
    return marks


def duplicate_vin_readings(first: str | None, repeat: str | None) -> set[str]:
    """Only consider a doubled adjacent glyph shared by two complete-looking readings."""
    raw = (first or "").strip().upper()
    if raw != (repeat or "").strip().upper() or not re.fullmatch(r"[A-HJ-NPR-Z0-9]{18}", raw):
        return set()
    return {vin for index, (left, right) in enumerate(zip(raw, raw[1:]))
            if left == right and (vin := normalize_order_vin(raw[:index] + raw[index + 1:]))}


async def photo_vin_before(
    session: AsyncSession, plate: str, vin: str, repair_date: date, *, source: PhotoVINHistory | None = None,
) -> PhotoVINHistory | None:
    orders = FleetOrderRow
    query = select(orders.number, orders.order_date, orders.summary).where(
        orders.plate == plate, orders.vin == vin, orders.vin_conflict.is_(False),
    )
    if source:
        query = query.where(orders.number == source.order_number, orders.order_date == source.order_date)
    evidence = []
    for row in await session.execute(query):
        try:
            order = json.loads(row.summary)
            if not isinstance(order, dict) or (order.get("plate"), order.get("number"), order.get("date")) != (
                plate, row.number, row.order_date,
            ):
                continue
            moment, _ = OrderCandidate(row.number, row.order_date, plate).sort_key()
        except (ValueError, TypeError):
            continue
        if moment.date() < repair_date:
            evidence.append((moment, row.number, row.order_date))
    if not evidence:
        return None
    _, number, order_date = max(evidence)
    return PhotoVINHistory(order_number=number, order_date=order_date)


async def photo_fleet_table(session: AsyncSession):
    """Use the verified current snapshot for new drafts, not for order-history joins."""
    if await session.get(ServiceMeta, CURRENT_FLEET_CATALOGUE):
        return CurrentFleetVehicleRow
    # Keep legacy draft preparation working before the first current export.
    # The 1C fill entry point still requires a confirmed current card.
    return FleetVehicleRow


async def photo_vehicle_evidence(
    session: AsyncSession, plate: str | None, vin: str | None,
) -> PhotoVehicleEvidence:
    orders = FleetOrderRow
    predicates = []
    if plate:
        predicates.append(orders.plate == plate)
    if vin:
        predicates.append(orders.vin == vin)
    fleet = await photo_fleet_table(session)
    cards = tuple("".join(raw.split()) for raw in await session.scalars(
        select(fleet.code).where(fleet.plate == plate).limit(2)
    )) if plate else ()
    vin_plates: set[str] = set()
    plate_vins: set[str] = set()
    disputed = False
    if predicates:
        rows = await session.execute(select(orders.plate, orders.vin, orders.vin_conflict, orders.vehicle_code)
                                     .where(or_(*predicates)).distinct())
        for row in rows:
            if vin and row.vin == vin:
                vin_plates.add(row.plate)
            if row.plate != plate:
                continue
            if row.vin:
                plate_vins.add(row.vin)
            if row.vin_conflict or (row.vehicle_code and cards and "".join(row.vehicle_code.split()) not in cards):
                disputed = True
    empty_authoritative_catalogue = bool(
        not cards and vin_plates and plate_vins and await session.get(ServiceMeta, "fleet.catalogue_at")
        and not await session.scalar(select(FleetVehicleRow.code).limit(1))
    )
    return PhotoVehicleEvidence(cards, frozenset(vin_plates), frozenset(plate_vins),
                                disputed, empty_authoritative_catalogue)


async def photo_mileage_before(
    session: AsyncSession, plate: str, vin: str | None, card_code: str, repair_date: date,
    *, certificate: str | None = None, minimum_mileage: int = 1,
) -> PhotoMileageBasis | None:
    estimated = await estimated_order_marks(session, {plate})
    rows = await session.execute(
        select(FleetOrderRow.number, FleetOrderRow.order_date, FleetOrderRow.summary, FleetOrderRow.vin,
               FleetOrderRow.vehicle_code, FleetOrderRow.vehicle_match_evidence, FleetOrderRow.snapshot)
        .where(FleetOrderRow.plate == plate, FleetOrderRow.vin_conflict.is_(False))
    )
    readings = []
    for row in rows:
        card = "".join((row.vehicle_code or "").split())
        if card and card != card_code or row.vin and vin and row.vin != vin:
            continue
        evidence = row.vehicle_match_evidence
        if evidence is not None and (not isinstance(evidence, dict) or evidence.get("status") == "revoked"
                                     or evidence.get("other_cards_missing_vin")):
            continue
        try:
            summary = json.loads(row.summary)
            if not isinstance(summary, dict) or (summary.get("plate"), summary.get("number"), summary.get("date")) != (
                plate, row.number, row.order_date,
            ):
                continue
            reading = summary.get("mileage")
            if type(reading) is not int or reading < minimum_mileage:
                continue
            order = OrderCandidate(row.number, row.order_date, plate, mileage=reading)
            anchored = card == card_code
            if not anchored and certificate and row.snapshot:
                snapshot = OneCSnapshot.model_validate(row.snapshot)
                anchored = (snapshot.source_identity_verified and order.matches_snapshot(snapshot)
                            and vehicle_display_certificate(plate, snapshot.vehicle_display) == certificate)
                if snapshot.source_identity_verified and not anchored:
                    continue
            if not anchored and not (vin and row.vin == vin):
                continue
            moment, _ = order.sort_key()
        except (ValueError, TypeError):
            continue
        # A supplier date has day precision. Same-day documents can follow the repair.
        if moment.date() < repair_date and not estimated.contains(plate, moment.date(), row.number, reading):
            readings.append((moment, row.number, reading))
    for moment, rows_at_time in groupby(sorted(readings, reverse=True), key=lambda row: row[0]):
        headed = list(rows_at_time)
        if len({km for _, _, km in headed}) == 1:
            _, number, reading = headed[0]
            return PhotoMileageBasis(date=moment.date(), mileage=reading, order_number=number)
    return None
