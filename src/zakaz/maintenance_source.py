"""Read odometer checkpoints and independently evidenced oil changes from the 1C cache."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.active_fleet import ActiveFleet, load_active_fleet
from zakaz.oil_store import card_code
from zakaz.one_c_fill import LEGACY_TEST_REASON_PREFIX, TEST_REASON_PREFIX
from zakaz.one_c_search import OrderCandidate, validated_plate, vehicle_display_certificate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotLine
from zakaz.order_vehicle_photo import estimated_order_marks
from zakaz.order_vin import normalize_order_vin
from zakaz.repair_reason import GEARBOX_OIL_CHANGE, GEARBOX_UNIT
from zakaz.service_oils import _mentions
from zakaz.storage import FleetOrderRow, VehicleHistoryRow

_MOSCOW = ZoneInfo("Europe/Moscow")
_ORDER = TypeAdapter(OrderCandidate)
_UNITS = {"engine", "gearbox"}
_UNIT = r"(?:двс|[амр]?кпп)"
_TO_PREFIX = r"(?:работы по )?т\.?\s*о\.?\s*[-:]?\s*"
_COMBINED_SERVICE_REASON = re.compile(rf"{_TO_PREFIX}двс\s*[,+]\s*акпп", re.I)
_TO_WORK = re.compile(rf"{_TO_PREFIX}{_UNIT}(?:\s*(?:/|\+|и)\s*{_UNIT})?", re.I)
_SERVICE_REASON_PREFIX = re.compile(rf"(?:{_TO_PREFIX}(?:двс|{GEARBOX_UNIT})|{GEARBOX_OIL_CHANGE}{GEARBOX_UNIT})\b", re.I)
_CONDITIONAL_SERVICE = re.compile(r"\?|\b(?:если|при\s+необходимости)\b", re.I)
_OIL_CHANGE = re.compile(
    r"(?:работы\s+по\s+замене|замена)\s+"
    r"(?:(моторного|трансмиссионного)\s+масла|масла\s+(?:в\s+)?(двс|двигател[ея]|[амр]?кпп|вариаторе))",
    re.I,
)

_GENERIC_SERVICE = re.compile(r"(?:работы по )?(?:т\.?\s*о\.?|техническое обслуживание)", re.I)
_SERVICE_PREFIX = re.compile(r"(?:работы по )?т\.?\s*о\.?(?=$|[\s\d(–—:-])", re.I)
_MATERIALS_ONLY = re.compile(r"^(?:выдал[аи]?|выданы?|выдача|заказаны?|заказал[аи]?)\b", re.I)
_GENERIC_DENIAL = re.compile(r"\b(?:не\s+(?:выполн\w*|сдела\w*|пров\w*)|отмен\w*|отказ\w*|отлож\w*)\b", re.I)
_ENGINE_OIL = re.compile(r"\b(?:масло\s+моторное|моторное\s+масло)\b", re.I)
_OIL_FILTER = re.compile(r"\b(?:фильтр\s+маслянн?ый|масляный\s+фильтр)\b", re.I)
_TRANSMISSION = re.compile(
    r"\b(?:[амр]?кпп|вариатор\w*|трансмисси\w*|коробк\w*|редуктор\w*|гур|atf|cvtf?|dsg|dct|dexron)\b", re.I,
)


def _normalized_label(label: str) -> str:
    return " ".join(label.casefold().split()).strip(" .")


@dataclass(frozen=True)
class ServiceAnchor:
    event_id: str
    mileage: int
    performed_at: datetime


@dataclass(frozen=True)
class VehicleAnchors:
    plate: str
    mileage: int
    measured_at: datetime
    services: dict[str, ServiceAnchor]


@dataclass(frozen=True)
class MileageReading:
    event_id: str
    measured_at: datetime
    gps_from: datetime
    mileage: int
    day_only: bool
    services: tuple[str, ...]
    vehicle_verified: bool = False


@dataclass(frozen=True)
class ReadingIssue:
    event_id: str
    measured_at: datetime
    reason: str


@dataclass(frozen=True)
class ReadingHistory:
    readings: tuple[MileageReading, ...]
    review: tuple[str, ...]
    uncertain_services: tuple[str, ...] = ()
    reading_issues: tuple[ReadingIssue, ...] = ()


@dataclass
class _Observation:
    plate: str
    number: str
    calendar_year: int
    at: datetime
    day_only: bool
    mileage: int | None
    performed: set[str] = field(default_factory=set)
    possible: set[str] = field(default_factory=set)
    pilot: bool = False
    data_issue: str = ""
    source_verified: bool = False
    vehicle_verified: bool = False

    @property
    def event_id(self) -> str:
        return f"1c:{self.calendar_year}:{self.number}"

    @property
    def gps_from(self) -> datetime:
        # A date without a clock includes that whole Moscow day. Counting only from
        # the next midnight avoids adding a trip that preceded the odometer reading.
        return self.at + timedelta(days=1) if self.day_only else self.at


def _work_kinds(label: str) -> set[str]:
    text = _normalized_label(label)
    if _TO_WORK.fullmatch(text):
        return _mentions(text)[0]
    match = _OIL_CHANGE.fullmatch(text)
    if match:
        unit = match[1] or match[2]
        return {"engine" if unit.startswith(("мотор", "двигател", "двс")) else "gearbox"}
    return set()


def _possible_kinds(reason: str | None) -> set[str]:
    """Recognize possible service separately from proof that the service was performed."""
    result = set()
    for part in re.split(r"[+,;\n]", reason or ""):
        part = re.sub(r"\bд\s*в\s*с\b", "двс", _normalized_label(part))
        if _MATERIALS_ONLY.match(part):
            continue
        mentioned, denied = _mentions(part)
        kinds = _work_kinds(part) | mentioned
        if kinds:
            result.update(kinds - denied)
        elif part == "замена масла" or _GENERIC_SERVICE.fullmatch(part):
            result.update(_UNITS)
        elif (_SERVICE_PREFIX.match(part) and not denied
              and not _GENERIC_DENIAL.search(part) and not _TRANSMISSION.search(part)):
            result.update(_UNITS)
    return result


def _has_engine_consumables(materials: list[SnapshotLine]) -> bool:
    names = [_normalized_label(row.name or "") for row in materials
             if row.quantity_actual is not None and row.quantity_actual > 0]
    engine_materials = [name for name in names if not _TRANSMISSION.search(name)]
    return (any(_ENGINE_OIL.search(name) for name in engine_materials)
            and any(_OIL_FILTER.search(name) for name in engine_materials))


def _mileage_issue(mileage: int | None) -> str:
    if mileage is not None and mileage < 0:
        return "неправдоподобный пробег одометра"
    return ""


def _utc_clock(value: datetime) -> datetime:
    return value.replace(tzinfo=_MOSCOW).astimezone(UTC)


def _number_date(number: str):
    if number.isascii() and number.isdecimal() and len(number) in (9, 11):
        try:
            return datetime.strptime(number[:6], "%y%m%d").date()
        except ValueError:
            pass
    return None


@dataclass(frozen=True)
class _RegisterEstimates:
    documents: set[tuple[date, str]]
    unconfirmed: set[tuple[str, date, int]]


async def _register_estimates(session: AsyncSession) -> _RegisterEstimates:
    # A known Alpha document keeps its number and day after a plate change.
    # Without a number never match by mileage alone across different cars.
    marks = await estimated_order_marks(session, None)
    return _RegisterEstimates({(day, number) for _, day, number in marks.saved}, marks.unknown)


def _register_observation(row, *, estimated: _RegisterEstimates) -> _Observation | None:
    plate, number, stamp, summary, snapshot = row
    order = _ORDER.validate_json(summary)
    if (validated_plate(order.plate), order.number, order.date) != (plate, number, stamp):
        return None
    moment, _ = order.sort_key()
    encoded = _number_date(number)
    # A day, month or year boundary can change in a legitimate correction.
    # A matching day/month with a different century is a conflict for review.
    date_issue = ""
    if (encoded and (encoded.month, encoded.day) == (moment.month, moment.day)
            and abs(encoded.year - moment.year) >= 100):
        date_issue = "дата заказа расходится с датой в его номере на столетие или больше"
    try:
        at = _utc_clock(moment)
    except OverflowError:
        date_issue = "дата заказа не представима с часовым поясом источника"
        at = moment.replace(tzinfo=UTC)
    reason = order.reason or ""
    normalized_reason = re.sub(r"\bд\s*в\s*с\b", "двс", reason, flags=re.I)
    # Only a standalone pair shares the ТО prefix: «ТО ДВС, ремонт АКПП» is not gearbox service.
    if _COMBINED_SERVICE_REASON.fullmatch(_normalized_label(normalized_reason)):
        normalized_reason = "ТО ДВС/АКПП"
    reason_parts = [_normalized_label(part) for part in re.split(
        rf"[+;\n]|,(?!\s*(?:если\b|при\s+необходимости\b|{_GENERIC_DENIAL.pattern}))",
        normalized_reason, flags=re.I,
    )]
    requested = _possible_kinds(normalized_reason)
    denied = _mentions(normalized_reason)[1]
    for part in reason_parts:
        if not (_SERVICE_REASON_PREFIX.match(part) or _SERVICE_PREFIX.match(part)):
            continue
        if _GENERIC_DENIAL.search(part):
            mentioned, explicitly_denied = _mentions(part)
            denied.update(explicitly_denied or mentioned or _UNITS)
    estimated_mileage = ((moment.date(), number) in estimated.documents
                         or (plate, moment.date(), order.mileage) in estimated.unconfirmed)
    obs = _Observation(plate, number, encoded.year if encoded else moment.year, at, moment.time() == time.min,
                       order.mileage, possible=set(requested),
                       pilot=estimated_mileage or reason.lstrip().startswith((TEST_REASON_PREFIX, LEGACY_TEST_REASON_PREFIX)),
                       data_issue=date_issue or _mileage_issue(order.mileage))
    # An explicit service in the official order reason is enough without a PDF or work table.
    if not obs.pilot:
        for part in reason_parts:
            if _SERVICE_REASON_PREFIX.match(part) and not _CONDITIONAL_SERVICE.search(part):
                obs.performed.update(_mentions(part)[0] - denied)
    for work in order.works:
        obs.possible.update(_possible_kinds(work))
    if snapshot:
        try:
            doc = OneCSnapshot.model_validate(snapshot)
        except ValidationError:
            return obs
        if not doc.source_identity_verified:
            return obs
        if not order.matches_snapshot(doc):
            if validated_plate(doc.plate) != plate:
                obs.data_issue = "у карточки и списка разные госномера"
            elif not order.matches_heading(doc.document.number, doc.document.date):
                obs.data_issue = "номер или дата карточки не совпадают со списком"
            else:
                obs.data_issue = "в карточке и списке указаны разные пробеги"
            return obs
        obs.source_verified = doc.mileage is not None and doc.mileage > 0
        if obs.mileage is None:
            obs.mileage = doc.mileage
            obs.data_issue = obs.data_issue or _mileage_issue(obs.mileage)
        has_engine_consumables = _has_engine_consumables(doc.materials)
        for work in doc.works:
            label = _normalized_label(work.name or "")
            kinds = _work_kinds(label)
            possible = _possible_kinds(label)
            if _GENERIC_SERVICE.fullmatch(label):
                if has_engine_consumables and "engine" in requested:
                    kinds.add("engine")
                possible = kinds or requested or possible
            obs.possible.update(possible)
            if work.quantity_actual is not None and work.quantity_actual > 0:
                obs.performed.update(kinds - denied)
    return obs


def _register_rows():
    """Only a live 1C composition checked since the list can supplement its fields."""
    from zakaz.fleet_store import _MERGED, _SNAPSHOT_CHECKED
    from zakaz.storage import ServiceMeta

    table = FleetOrderRow
    # A full register refresh retains unchanged PDFs for the history viewer.
    # Their contents (including a previous STS) are not fresh service evidence.
    stale = or_(
        table.document_at < VehicleHistoryRow.checked_at,
        table.pdf.is_not(None) & table.document_at.is_(None),
        table.snapshot[_SNAPSHOT_CHECKED].as_string().is_not(None),
    )
    return select(
        table.plate, table.number, table.order_date, table.summary,
        case((stale, None), else_=table.snapshot).label("snapshot"),
        table.vin, table.vin_conflict, table.vehicle_code, table.vehicle_match_evidence,
        ServiceMeta.key.is_not(None).label("partial"),
    ).select_from(table).outerjoin(
        VehicleHistoryRow, VehicleHistoryRow.plate == table.plate,
    ).outerjoin(ServiceMeta, ServiceMeta.key == _MERGED + table.plate)


def _current_plates_by_vin(active: ActiveFleet) -> dict[str, str]:
    # load_active_fleet already excludes VINs claimed by several active plates.
    return {cars[0].vin: plate for plate, cars in active.cards.items()
            if len(cars) == 1 and cars[0].vin}


def _register_plate(row, current_plates: Mapping[str, str]) -> str:
    """Never infer an old plate from a suffix, a model or another order on it."""
    vin = normalize_order_vin(row.vin)
    return current_plates.get(vin, row.plate) if vin else row.plate


def _latest(plate: str, observations: list[_Observation], now: datetime) -> VehicleAnchors | None:
    eligible = [o for o in observations if o.at <= now]
    measured = sorted((o for o in eligible if o.mileage and o.mileage > 0 and o.gps_from <= now),
                      key=lambda o: o.gps_from, reverse=True)
    if not measured:
        return None
    base = measured[0]
    history = _mileage_history(eligible, now, [])
    accepted = {reading.event_id for reading in history.readings}
    if base.event_id not in accepted:
        return None
    services, _ = _service_state(eligible, base.mileage, accepted)
    return VehicleAnchors(plate, base.mileage, base.gps_from, services)


def _jump(earlier_at: datetime, earlier_km: int, later_at: datetime, later_km: int) -> bool:
    return later_km - earlier_km > 500 + 300 * (later_at - earlier_at).total_seconds() / 3600


def _service_state(eligible: list[_Observation], mileage: int, accepted_ids: set[str] | None = None):
    services = {}
    uncertain = []
    for kind in sorted(_UNITS):
        candidates = [o for o in eligible if kind in o.performed or kind in o.possible]
        if not candidates:
            continue
        latest = max(o.at.astimezone(_MOSCOW).date() for o in candidates)
        last_day = [o for o in candidates if o.at.astimezone(_MOSCOW).date() == latest]
        if all(not o.day_only for o in last_day):
            latest_time = max(o.at for o in last_day)
            last_day = [o for o in last_day if o.at == latest_time]
        # A new unconfirmed service request, a missing
        # reading or conflicting same-day records require reconciliation first.
        # All copies of the event must agree on this unit, not necessarily
        # on the other one. A missing mention in one copy is not confirmation.
        unconfirmed = {o.event_id for o in eligible if kind not in o.performed}
        if any(o.data_issue or o.event_id in unconfirmed or not o.mileage or o.mileage <= 0 or o.mileage > mileage
               or (accepted_ids is not None and o.event_id not in accepted_ids)
               for o in last_day) or len({o.mileage for o in last_day}) != 1:
            uncertain.append(kind)
            continue
        event = max(last_day, key=lambda o: (o.at, o.number))
        services[kind] = ServiceAnchor(event.event_id, event.mileage, event.at)
    return services, tuple(uncertain)


def _official_order_issue(row, code, certificate):
    evidence = row.vehicle_match_evidence if isinstance(row.vehicle_match_evidence, dict) else {}
    if row.vin_conflict or evidence.get("status") == "revoked":
        return "есть противоречие в подтверждении машины"
    if code is not None and row.vehicle_code is not None and card_code(row.vehicle_code) != code:
        return "документ относится к другой карточке 1С"
    if certificate and evidence.get("sts") and certificate != evidence["sts"]:
        return "СТС в подтверждении заказа и текущей карточке 1С различаются"
    if isinstance(row.snapshot, dict) and row.snapshot.get("source_identity_verified") is True:
        reported = vehicle_display_certificate(row.plate, row.snapshot.get("vehicle_display"))
        if certificate and reported and certificate != reported:
            return "СТС в документе и карточке 1С различаются"
    return None


async def _observations(sessions: async_sessionmaker[AsyncSession], plates: Collection[str] | None,
                        vehicle_codes: Mapping[str, str] | None = None, now: datetime | None = None,
                        *, active: ActiveFleet | None = None):
    wanted = None if plates is None else {p for v in plates if (p := validated_plate(v))}
    if vehicle_codes is not None:
        wanted = set(vehicle_codes) if wanted is None else wanted & vehicle_codes.keys()
    if wanted == set():
        return {}, set(), {}
    by_plate = defaultdict(list)
    issues = defaultdict(list)
    async with sessions() as session:
        active = active or await load_active_fleet(session)
        ambiguous = active.conflicts | {p for p, cards in active.cards.items() if len(cards) > 1}
        targets = _current_plates_by_vin(active)
        rows = _register_rows()
        if wanted is not None:
            ambiguous &= wanted
            vins = {vin for vin, plate in targets.items() if plate in wanted}
            rows = rows.where(or_(FleetOrderRow.plate.in_(wanted), FleetOrderRow.vin.in_(vins)))
        estimated = await _register_estimates(session)
        official_vins = defaultdict(set)
        if vehicle_codes is not None:
            for plate in wanted - ambiguous:
                card = active.unique(plate)
                if not card or card.code != vehicle_codes[plate]:
                    issues[plate].append("Карточка машины изменилась в справочнике 1С")
        for row in await session.execute(rows):
            plate = _register_plate(row, targets)
            if (plate in ambiguous or (wanted is not None and plate not in wanted)
                    or validated_plate(row.plate) != row.plate):
                continue
            card = active.unique(plate)
            if vehicle_codes is not None and (not card or card.code != vehicle_codes[plate]):
                continue
            if row.partial:
                issues[plate].append("История заказов 1С требует полной сверки")
                continue
            try:
                obs = _register_observation(row[:5], estimated=estimated)
            except (ValidationError, ValueError):
                issues[plate].append(f"Документ {row.number}: не удалось прочитать дату или поля записи")
                continue
            if obs is None:
                issues[plate].append(f"Документ {row.number}: госномер, номер или дата расходятся с записью в списке")
                continue
            if obs.pilot or (now is not None and obs.at > now):
                continue

            # Validate the original order under its own plate before assigning
            # it to the current card. STS can change with the plate, VIN cannot.
            vin = normalize_order_vin(row.vin)
            moved = plate != row.plate
            record = card is not None and card.base == "Alpha"
            code = card.code if record else None
            certificate = card.certificate if record and not moved else None
            problem = _official_order_issue(row, code, certificate)
            evidence = row.vehicle_match_evidence if isinstance(row.vehicle_match_evidence, dict) else {}
            snapshot = row.snapshot if isinstance(row.snapshot, dict) else {}
            verified = snapshot.get("source_identity_verified") is True
            if card and not record and (not card.vin or vin != card.vin):
                problem = "заказ не подтверждён VIN действующей карточки другой базы"
            if problem:
                obs.data_issue = problem
            values = [vin, evidence.get("master_vin")]
            if card:
                values.append(card.vin)
            if verified:
                values.append(snapshot.get("vin"))
            official_vins[plate].update(v for value in values if (v := normalize_order_vin(value)))
            obs.vehicle_verified = bool(
                (card and card.vin and vin == card.vin)
                or (code and card_code(row.vehicle_code or "") == code)
                or (certificate and verified
                    and vehicle_display_certificate(plate, snapshot.get("vehicle_display")) == certificate)
            )
            by_plate[plate].append(obs)
        for plate, vins in official_vins.items():
            if len(vins) > 1:
                issues[plate].append("У заказов 1С с этим госномером разные VIN")
    return by_plate, ambiguous, issues


def _cutoff(now: datetime | None) -> datetime:
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("Передайте время с часовым поясом.")
    return now


async def load_maintenance_anchors(sessions: async_sessionmaker[AsyncSession], *,
                                   now: datetime | None = None, plates: Collection[str] | None = None
                                   ) -> dict[str, VehicleAnchors]:
    """Use registered mileage and confirmed service. Return UTC boundaries for STELS."""
    now = _cutoff(now)
    by_plate, _, issues = await _observations(sessions, plates, now=now)
    return {plate: anchors for plate, obs in by_plate.items()
            if not issues.get(plate) and (anchors := _latest(plate, obs, now))}


def _disputed_initial_mileage(batches, index: int, confirmed: set[str]) -> bool:
    if index + 1 >= len(batches):
        return False
    moment, current = batches[index]
    following_at, following = batches[index + 1]
    if any(reading.event_id in confirmed for reading in current):
        return False
    if len({reading.mileage for reading in following}) != 1:
        return False
    if not any(reading.event_id in confirmed for reading in following):
        return False
    # Compare magnitude across the real time interval. A verified 1C document
    # can recover the timeline from an implausibly high, unverified first row.
    return _jump(moment, following[0].mileage, following_at, current[0].mileage)


def _mileage_history(observations: list[_Observation], now: datetime, issues: list[str]) -> ReadingHistory:
    eligible = [o for o in observations if o.at <= now]
    if issues:
        # A disputed vehicle or incomplete list cannot establish an odometer.
        # Preserve the specific document diagnostics alongside the fleet issue.
        details = {f"Документ {o.number}: {o.data_issue}" for o in eligible if o.data_issue}
        return ReadingHistory((), tuple(sorted(details.union(issues))))
    candidates = []
    review = []
    reading_issues = []
    by_id = sorted(eligible, key=lambda o: o.event_id)
    for _, versions in groupby(by_id, key=lambda o: o.event_id):
        rows = list(versions)
        row = rows[0]
        problem = next((o.data_issue for o in rows if o.data_issue), "")
        if not problem and len({(o.at, o.day_only, o.mileage) for o in rows}) > 1:
            problem = "несколько записей одного документа с разными датами или пробегами"
        if problem:
            review.append(f"Документ {row.number}: {problem}")
            reading_issues.extend(ReadingIssue(o.event_id, o.at, problem) for o in rows)
            continue
        if not row.mileage or row.mileage < 0:
            if any(o.performed for o in rows):
                problem = "у выполненного ТО отсутствует достоверный пробег"
                review.append(f"Документ {row.number}: {problem}")
                reading_issues.append(ReadingIssue(row.event_id, row.at, problem))
            continue
        if row.gps_from <= now:
            performed = tuple(sorted(set.intersection(*(o.performed for o in rows))))
            candidates.append(MileageReading(row.event_id, row.at, row.gps_from, row.mileage, row.day_only,
                                             performed, vehicle_verified=all(o.vehicle_verified for o in rows)))

    # When one timestamp conflicts, discard the whole group and continue from
    # the last trusted reading. A subsequent valid observation can still advance it.
    accepted: list[MileageReading] = []
    candidates.sort(key=lambda r: (r.gps_from, r.event_id))
    batches = [(moment, list(batch)) for moment, batch in groupby(candidates, key=lambda r: r.gps_from)]
    confirmed = {o.event_id for o in eligible if o.source_verified}
    for index, (moment, readings) in enumerate(batches):
        km = readings[0].mileage
        previous = accepted[-1] if accepted else None
        if any(r.mileage != km for r in readings):
            reason = "разные пробеги в один момент"
        elif previous and km < previous.mileage:
            reason = "пробег ниже предыдущего подтверждённого"
        elif previous and _jump(previous.gps_from, previous.mileage, moment, km):
            reason = "неправдоподобный скачок пробега"
        elif not previous and _disputed_initial_mileage(batches, index, confirmed):
            reason = "начальный пробег расходится с последующим проверенным замером"
        else:
            accepted.extend(readings)
            continue
        numbers = ", ".join(r.event_id.rsplit(":", 1)[-1] for r in readings)
        review.append(f"Документ {numbers}: {reason}")
        reading_issues.extend(ReadingIssue(r.event_id, r.measured_at, reason) for r in readings)
    _, uncertain = _service_state(eligible, accepted[-1].mileage if accepted else 0, {r.event_id for r in accepted})
    return ReadingHistory(tuple(accepted), tuple(sorted(set(review))), uncertain, tuple(reading_issues))


async def load_mileage_readings(sessions: async_sessionmaker[AsyncSession], *,
                                plates: Collection[str] | None = None, now: datetime | None = None,
                                vehicle_codes: Mapping[str, str] | None = None,
                                ) -> dict[str, ReadingHistory]:
    """Read only 1C orders. With vehicle codes, require the same current fleet cards."""
    now = _cutoff(now)
    by_plate, ambiguous, issues = await _observations(sessions, plates, vehicle_codes, now)
    result = {p: _mileage_history(by_plate.get(p, []), now, issues.get(p, []))
              for p in by_plate.keys() | issues.keys()}
    for plate in ambiguous:
        result[plate] = ReadingHistory((), ("Одному госномеру соответствуют несколько машин в 1С",))
    return result
