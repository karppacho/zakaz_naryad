"""Combine registered repairs and vehicle-card originals in the five-column report."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from zakaz.one_c_search import validated_plate
from zakaz.vehicle_attachments import AttachmentLine

RepairRow = tuple[date | None, str, str, str, Decimal | None]


@dataclass(frozen=True)
class RegisterRepair:
    when: datetime
    number: str
    plate: str
    model: str
    reason: str
    total: Decimal | None

    @property
    def row(self) -> RepairRow:
        return (self.when.date(), self.plate, self.model, self.reason, self.total)


@dataclass(frozen=True)
class ArchiveRepair:
    vehicle_code: str
    source_id: str
    sha: str
    registration: str
    model: str
    filename: str
    status: str | None
    number: str | None
    day: date | None
    total: Decimal | None
    detail: str | None
    works: tuple[str, ...]
    lines: tuple[AttachmentLine, ...] = ()
    # None: no additional original check required; False: proof was required but unavailable.
    plate_verified: bool | None = None

    @property
    def vehicle(self) -> str:
        # Two cards with invalid/missing registrations cannot establish the same car.
        return validated_plate(self.registration) or f"карточка {self.vehicle_code}"

    @property
    def reconciled(self) -> bool:
        if any(line.amount is None and (line.kind == "work" or line.price is not None) for line in self.lines):
            return False
        amounts = [line.amount for line in self.lines if line.amount is not None]
        return bool(amounts) and sum(amounts, Decimal(0)) == self.total


@dataclass
class RepairCounts:
    archive_sources: int = 0
    archive_rows: int = 0
    archive_amounts: int = 0
    review_rows: int = 0
    duplicate_attachments: int = 0
    matched_register: int = 0
    filled_register_totals: int = 0
    review_reasons: dict[str, int] = field(default_factory=dict)


def _number_key(value: str | None) -> str:
    # Drop padding only on wholly numeric numbers; an issuer's prefix/suffix is identity.
    value = (value or "").strip().upper()
    return (value.lstrip("0") or "0") if value.isdecimal() else value


def merge_archive(register: tuple[RegisterRepair, ...], archive: list[ArchiveRepair]):
    counts = RepairCounts(archive_sources=len(archive))
    output = [r.row for r in register]
    reg_numbers = defaultdict(list)
    reg_amounts = set()
    for index, order in enumerate(register):
        plate = validated_plate(order.plate)
        key = _number_key(order.number)
        if plate and key:
            reg_numbers[plate, key, order.when.year].append(index)
        if plate and order.total is not None:
            reg_amounts.add((plate, order.when.date(), order.total))

    confirmed = defaultdict(set)
    for order in archive:
        if order.plate_verified and validated_plate(order.registration):
            confirmed[order.sha].add(order.vehicle)
    preliminary = {r.sha for r in archive if "предварительн" in ((r.detail or "") + " " + r.filename).casefold()}
    vehicles_by_sha = defaultdict(set)
    unique = {}
    for order in archive:
        # Ignore a competing card only when the original explicitly identifies a linked car.
        if len(confirmed[order.sha]) == 1 and order.vehicle not in confirmed[order.sha]:
            continue
        vehicles_by_sha[order.sha].add(order.vehicle)
        # Same bytes attached more than once to the same vehicle represent one original.
        unique.setdefault((order.vehicle, order.sha), order)
    counts.duplicate_attachments = len(archive) - len(unique)
    by_number = defaultdict(list)
    documents = []
    proven_orders = set()
    for order in unique.values():
        if (order.status == "parsed" and order.day and order.number and order.reconciled
                and order.plate_verified is not False
                and len(vehicles_by_sha[order.sha]) == 1 and validated_plate(order.registration)):
            signature = (order.vehicle, _number_key(order.number), order.day, order.total, order.detail, order.lines,
                         order.sha in preliminary)
            if signature in proven_orders:
                counts.duplicate_attachments += 1
                continue
            proven_orders.add(signature)
        if order.number and order.day:
            by_number[order.vehicle, _number_key(order.number), order.day.year].append(order)
        documents.append(order)

    unmatched = []
    for order in documents:
        vehicle = order.vehicle
        number = _number_key(order.number)
        identity = (vehicle, number, order.day.year if order.day else None)
        reg_group = reg_numbers.get(identity, [])
        siblings = by_number.get(identity, [])
        note = ""
        if len(vehicles_by_sha[order.sha]) > 1:
            note = "оригинал прикреплён к разным автомобилям"
        elif not validated_plate(order.registration) or order.plate_verified is False:
            note = "требуется подтвердить госномер"
        elif order.status != "parsed" or not number or not order.day or order.total is None:
            note = "требуется сверка оригинала"
        elif not order.reconciled:
            note = "суммы строк не подтверждают итог"
        elif order.sha in preliminary:
            note = "предварительный заказ-наряд"
        elif len(siblings) > 1:
            # Suppliers restart numbering in another year. Within the same year a
            # second different original may be a correction or a separate repair.
            note = "в архиве есть другой оригинал с тем же номером у этой машины"
        elif reg_group:
            exact = [i for i in reg_group if register[i].when.date() == order.day]
            if len(exact) == 1 and (register[exact[0]].total in (None, order.total)):
                index = exact[0]
                if register[index].total is None:
                    day, plate, model, reason, _ = output[index]
                    output[index] = day, plate, model, reason, order.total
                    reg_amounts.add((vehicle, order.day, order.total))
                    counts.filled_register_totals += 1
                counts.matched_register += 1
                continue
            note = "номер есть в журнале 1С, сверьте дату и сумму"
        unmatched.append((order, note))

    for order, note in unmatched:
        # Check weak matches after every exact match has finished supplying
        # missing register totals. Input order must not affect counted expenses.
        if not note and (order.vehicle, order.day, order.total) in reg_amounts:
            note = "в журнале 1С есть ремонт на ту же дату и сумму с другим номером"
        registration = validated_plate(order.registration) or order.registration or f"Карточка {order.vehicle_code}"
        title = f"Архив · заказ-наряд №{order.number}" if order.number else f"Архив · {order.filename}"
        if note:
            title += f" · На сверку — {note}"
            counts.review_rows += 1
            counts.review_reasons[note] = counts.review_reasons.get(note, 0) + 1
        else:
            counts.archive_amounts += 1
        if order.works:
            # Repair files contain no dedicated reason field. Label the actual work names.
            title += " · Работы — " + ", ".join(order.works)
        output.append((order.day, registration, order.model, title, None if note else order.total))
        counts.archive_rows += 1

    # The verified register is already sorted by datetime and document number.
    # A stable date sort preserves that ordering and puts unknown dates last.
    output.sort(key=lambda row: (row[0] is not None, row[0] or date.min), reverse=True)
    return tuple(output), counts
