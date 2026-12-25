"""Read-only order entries from the 1C vehicle history."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from zakaz.domain import normalize_plate

if TYPE_CHECKING:
    from zakaz.onec_snapshot import OneCSnapshot


_LETTER = "[АВЕКМНОРСТУХ]"
_FULL_PLATE = re.compile(rf"{_LETTER}[0-9]{{3}}{_LETTER}{{2}}[0-9]{{2,3}}")
_PLATE_QUERY = re.compile(rf"{_LETTER}?[0-9]{{3}}(?:{_LETTER}(?:{_LETTER}[0-9]{{0,3}})?)?")


def validated_plate(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    plate = normalize_plate(value)
    return plate if _FULL_PLATE.fullmatch(plate) else None


def vehicle_display_certificate(plate: str, display: object) -> str | None:
    match = re.fullmatch(r"(.+?)\s+[-–—]\s+([0-9]{10})\s*", display) if isinstance(display, str) else None
    return match[2] if match and validated_plate(match[1]) == plate else None


def validated_plate_query(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    query = normalize_plate(value)
    return query if _PLATE_QUERY.fullmatch(query) else None


def plate_matches_query(plate: str, query: str) -> bool:
    full = validated_plate(plate)
    fragment = validated_plate_query(query)
    if not full or not fragment:
        return False
    if _FULL_PLATE.fullmatch(fragment):
        return full == fragment
    # A fragment starting with digits begins at the serial number, never at the region.
    start = 1 if fragment[0].isdigit() else 0
    return full.startswith(fragment, start)


@dataclass(frozen=True)
class FleetVehicle:
    code: str
    registration: str
    model: str = ""
    registration_certificate: str | None = None
    vin: str | None = None
    division: str | None = None
    vehicle_status: str | None = None


def _order_date_key(date: str) -> str:
    # The register and the native tab can present midnight as 0:00:00 or 00:00:00.
    return re.sub(r" ([0-9]):(?=[0-9]{2}:[0-9]{2}\Z)", r" 0\1:", date)


@dataclass(frozen=True)
class OrderCandidate:
    number: str
    date: str
    plate: str
    mileage: int | None = None
    works: tuple[str, ...] = ()
    total: Decimal | None = None
    # Missing or ambiguous list column: read the reason from the selected page's cards.
    # An empty string is a confirmed empty field. Neither value identifies the order.
    reason: str | None = field(default=None, compare=False)
    vin: str | None = field(default=None, compare=False)

    def matches_heading(self, number: str, date: str) -> bool:
        # A list may display the day while the document heading also has the time.
        if len(self.date) == 10:
            date = date.split(" ")[0]
        return self.number == number and _order_date_key(self.date) == _order_date_key(date)

    def matches_snapshot(self, snapshot: OneCSnapshot) -> bool:
        return (snapshot.plate == normalize_plate(self.plate)
                and self.matches_heading(snapshot.document.number, snapshot.document.date)
                and (self.mileage is None or snapshot.mileage is None or self.mileage == snapshot.mileage))

    def sort_key(self) -> tuple[datetime, str]:
        date_format = "%d.%m.%Y %H:%M:%S" if " " in self.date else "%d.%m.%Y"
        return datetime.strptime(self.date, date_format), self.number


@dataclass(frozen=True)
class OrderChoices:
    candidates: tuple[OrderCandidate, ...]
    complete: bool

    def complete_for(self, plate: str) -> bool:
        if not self.complete:
            return False
        days: dict[tuple[str, str], set[str]] = {}
        for row in self.candidates:
            if normalize_plate(row.plate) != plate:
                return False
            day, _, time = _order_date_key(row.date).partition(" ")
            times = days.setdefault((row.number, day), set())
            # Duplicate keys and mixed precision cannot select a unique row.
            if time in times or (times and (not time or "" in times)):
                return False
            times.add(time)
        return True
