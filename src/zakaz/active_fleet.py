"""One identity per current vehicle, shared by the GPS collector and both TO calculations."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from zakaz.contract_check_source import BASES
from zakaz.fleet_suffix import SuffixCheck, check_suffixes
from zakaz.one_c_search import validated_plate, vehicle_display_certificate
from zakaz.order_vin import normalize_order_vin
from zakaz.storage import CURRENT_FLEET_CATALOGUE, ServiceMeta


@dataclass(frozen=True)
class ActiveCar:
    base: str
    code: str
    plate: str
    model: str
    certificate: str | None
    vin: str | None


@dataclass(frozen=True)
class ActiveFleet:
    cards: dict[str, tuple[ActiveCar, ...]]
    conflicts: set[str]
    unique_suffix_vins: frozenset[str] = frozenset()
    suffix_check: SuffixCheck | None = None

    def suffix_is_unique(self, vin: str) -> bool:
        # Cached matches do not retain which 6–8 digits were printed. Prove
        # uniqueness even for the shortest suffix, or require another check.
        return vin in self.unique_suffix_vins

    def codes(self, plate: str) -> list[str]:
        return [car.code for car in self.cards.get(plate, ())]

    def unique(self, plate: str) -> ActiveCar | None:
        choices = self.cards.get(plate, ())
        return choices[0] if len(choices) == 1 else None


async def load_active_fleet(session: AsyncSession, *, suffix_at: datetime | None = None) -> ActiveFleet:
    """Read the last committed *filtered* snapshots. Never fall back to fleet_vehicles."""
    from zakaz.fleet_store import read_current_fleet_snapshot

    grouped = defaultdict(list)
    plates_by_vin = defaultdict(set)
    comparison_keys = defaultdict(set)
    unidentified_vins = set()
    snapshots = []
    conflicts = set()
    for base in BASES:
        # Legacy databases without the filtered catalogue cannot prove membership.
        if base == "Alpha" and await session.get(ServiceMeta, CURRENT_FLEET_CATALOGUE) is None:
            continue
        snapshot = await read_current_fleet_snapshot(session, base=base)
        if not snapshot:
            continue
        if suffix_at is not None:
            snapshots.append(snapshot)
        for row in snapshot["vehicles"]:
            # Rows rejected as cards (e.g. unknown plate) can still contest a suffix.
            vin = normalize_order_vin(row.get("vin"))
            key_vin = vin or normalize_order_vin(row.get("vin_visual"))
            plate = row["plate"]
            if not plate or validated_plate(plate) != plate:
                if key_vin:
                    unidentified_vins.add(key_vin)
                continue
            code = "".join(row["code"].split())
            # Preserve existing Alpha cycle and tracker keys. Other bases have
            # independent numbering, so the same raw code is not the same car.
            key = code if base == "Alpha" else f"{base}:{code}"
            if not code or len(key) > 100 or ":" in code:
                conflicts.add(plate)
                continue
            # A visual key can expose a conflict, never prove ownership, merge
            # cards or enable a cached short VIN. Keep ActiveCar.vin strict.
            if row.get("vin_issue"):
                conflicts.add(plate)
            if key_vin:
                plates_by_vin[key_vin].add(plate)
                comparison_keys[plate].add(key_vin)
            certificate = row.get("registration_certificate") or vehicle_display_certificate(plate, row["registration"])
            grouped[plate].append(ActiveCar(base, key, plate, row["model"], certificate, vin))

    for key_vin, owners in plates_by_vin.items():
        if len(owners) > 1 or key_vin in unidentified_vins:
            conflicts.update(owners)
    cards = {}
    for plate, rows in grouped.items():
        if plate in conflicts:
            continue
        bases = {row.base for row in rows}
        if len(bases) == 1:
            # Preserve real duplicates; never silently take the first card.
            cards[plate] = tuple(rows)
            continue
        vins = {row.vin for row in rows if row.vin}
        certificates = {row.certificate for row in rows if row.certificate}
        same_certificate = len(certificates) == 1 and all(row.certificate for row in rows)
        if (len(bases) != len(rows) or len(comparison_keys[plate]) > 1
                or not (same_certificate or all(row.vin for row in rows))):
            conflicts.add(plate)
            continue
        # The same VIN can have distinct certificates in Alpha and Beta.
        # Keep the card of the order register; never transfer a foreign STS.
        primary = min(rows, key=lambda car: BASES.index(car.base))
        cards[plate] = (replace(primary, vin=next(iter(vins), None)),)
    if suffix_at is None:
        return ActiveFleet(cards, conflicts)
    check = check_suffixes(snapshots, at=suffix_at)
    unique = frozenset(rows[0].vin for rows in cards.values()
                       if len(rows) == 1 and rows[0].vin in check.eligible_vins)
    return ActiveFleet(cards, conflicts, unique, check)
