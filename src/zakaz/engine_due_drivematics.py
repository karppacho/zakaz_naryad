"""Use the imported Drivematics odometer with VIN-scoped 1C maintenance history."""

from asyncio import to_thread
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from logging import getLogger
from pathlib import Path
from sqlite3 import Error as SQLiteError

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .active_fleet import load_active_fleet
from .drivematics_roster import ExportCoverage, choose_export, expected_roster, report_receipts
from .drivematics_store import DrivematicsReadingRow, DrivematicsReportRow
from .engine_due import (
    ALERT_OVERRUN_KM,
    ENGINE_INTERVAL_KM,
    GEARBOX_INTERVAL_ISSUE,
    SERVICE_LABELS,
    EngineReading,
    GearboxIntervals,
    SourceUnavailable,
)
from .maintenance_source import (
    _current_plates_by_vin,
    _cutoff,
    _mileage_history,
    _Observation,
    _register_estimates,
    _register_observation,
    _register_plate,
    _register_rows,
    _service_state,
)
from .mileage_trust import cycle_growth_issue, suspicious_growth
from .odometer_evidence import list_odometer_evidence
from .oil_store import card_code
from .one_c_search import validated_plate
from .onec_snapshot import OneCSnapshot
from .order_vehicle_match import _BASES
from .order_vin import document_vin_candidates, normalize_order_vin
from .service import aware
from .storage import FleetOrderRow
from .telematics_schedule import MOSCOW, moscow_slot

_SOURCE = "drivematics"
_LOG = getLogger(__name__)
_REPORT_MAX_AGE = timedelta(hours=26)


@dataclass(frozen=True)
class _Order:
    observation: _Observation
    vin: str | None
    code: str | None
    identity_conflict: bool


def _review(plate: str, vin: str, issue: str, *, code: str | None = None) -> EngineReading:
    key = f"1c:{code}" if code else f"vin:{vin}"
    return EngineReading(_SOURCE, key, plate, issue=issue)


@dataclass(frozen=True)
class _Sample:
    exported_at: datetime
    mileage_km: int
    measured_at: datetime | None


@dataclass(frozen=True)
class _Snapshot:
    rows: list[DrivematicsReadingRow]
    history: dict[str, list[_Sample]]
    coverage: ExportCoverage
    expected: frozenset[str] | None


async def _report(
    sessions: async_sessionmaker[AsyncSession],
    now: datetime,
    not_before: datetime | None,
    deadline: datetime | None,
    database: Path | None,
) -> _Snapshot:
    report, reading = DrivematicsReportRow, DrivematicsReadingRow
    cutoff = (min(now, deadline) if deadline is not None else now).astimezone(UTC)
    async with sessions() as session:
        latest = await session.scalar(select(report).order_by(report.exported_at.desc()).limit(1))
        if latest is None:
            raise SourceUnavailable("Нет импортированного отчёта Драйвматики.")
        latest_at = aware(latest.exported_at)
        if not_before is None and latest_at > now:
            raise SourceUnavailable("Время выгрузки Драйвматики позднее текущего.")
        day = (not_before or latest_at).astimezone(MOSCOW).date()
        roster = None
        if database is not None:
            roster = await to_thread(expected_roster, database, day, confirmed_before=cutoff)
        expected = None if roster is None else roster.vins
        start = (not_before or moscow_slot(latest_at, datetime.min.time())).astimezone(UTC)
        if cutoff < start:
            raise SourceUnavailable("Утренний отчёт Драйвматики за сегодня ещё не получен.")

        receipts = None
        if not_before is not None and database is not None:
            receipts = await to_thread(report_receipts, database, cutoff, start=start)
        reports = list(await session.scalars(
            select(report).where(report.exported_at >= start, report.exported_at <= cutoff)
            .order_by(report.exported_at)
        ))
        eligible = {
            item.id: item for item in reports
            if receipts is None or (aware(item.exported_at), item.content_sha256) in receipts
        }
        candidate_rows: dict[int, list[DrivematicsReadingRow]] = {key: [] for key in eligible}
        for item in await session.scalars(
            select(reading).where(reading.report_id.in_(eligible)).order_by(reading.vin)
        ):
            candidate_rows[item.report_id].append(item)
        chosen = choose_export(expected, {key: {row.vin for row in rows} for key, rows in candidate_rows.items()})
        if chosen is None:
            if not_before is not None:
                raise SourceUnavailable("Утренний отчёт Драйвматики за сегодня ещё не получен.")
            raise SourceUnavailable("В последнем отчёте Драйвматики нет показаний.")
        exported = aware(eligible[chosen].exported_at)
        if now - exported > _REPORT_MAX_AGE:
            raise SourceUnavailable("Отчёт Драйвматики старше 26 часов.")

        rows = candidate_rows[chosen]
        vins = {row.vin for row in rows}
        history: dict[str, list[_Sample]] = defaultdict(list)
        journal = select(reading.vin, reading.mileage_km, reading.measured_at, report.exported_at).join(
            report, report.id == reading.report_id,
        ).where(
            reading.vin.in_(vins),
            report.id != chosen,
            or_(report.exported_at < start, report.id.in_(eligible)),
        ).order_by(report.exported_at)
        for vin, mileage, measured, stamp in await session.execute(journal):
            history[vin].append(_Sample(aware(stamp), mileage, measured))

        coverage = ExportCoverage(
            exported, len(vins), None if expected is None else len(expected),
            None if expected is None else len(vins & expected),
            0 if expected is None else len(vins - expected),
        )
        return _Snapshot(rows, history, coverage, expected)


def _order(row, certificate_owners, now: datetime, *, estimated, current=None) -> _Order | None:
    observation = _register_observation(row[:5], estimated=estimated)
    if observation is None:
        raise ValueError("Реквизиты заказа расходятся с журналом.")
    if observation.at > now or observation.pilot:
        return None

    evidence = row.vehicle_match_evidence or {}
    if not isinstance(evidence, dict):
        evidence = {}
    code = card_code(row.vehicle_code) if row.vehicle_code else None
    basis = evidence.get("basis")
    certificate = evidence.get("sts")
    valid_code = (
        code is not None and isinstance(basis, str) and basis in _BASES
        and evidence.get("status") != "revoked"
        and isinstance(certificate, str)
        and certificate_owners.get((row.plate, certificate)) == [code]
    )
    vin = normalize_order_vin(row.vin)
    if current and current.plate != row.plate and current.vin == vin:
        # A previous STS belongs to the old plate. Do not silently override
        # evidence pointing to another Alpha card or a revoked match.
        valid_code = code == current.code
    # Alpha's order code/STS cannot identify a different base's local card.
    # An independently indexed VIN can, unless the original evidence disagrees.
    foreign = current is not None and current.base != "Alpha"
    if foreign:
        valid_code = bool(vin and vin == current.vin)
        code = current.code if valid_code else None
    master_vin = normalize_order_vin(evidence.get("master_vin")) if valid_code else None
    claimed_vins = {claimed for claimed in (vin, master_vin) if claimed}
    if row.snapshot:
        try:
            document = OneCSnapshot.model_validate(row.snapshot)
        except ValidationError:
            document = None
        if document is not None and document.source_identity_verified:
            claimed_vins.update(document_vin_candidates(document))
    conflict = (
        row.vin_conflict or (row.vehicle_code is not None and not valid_code)
        or evidence.get("status") == "revoked" or len(claimed_vins) > 1
    )
    # The VIN cache reconciles the register and the verified original. A
    # cached original alone does not override an unset or disputed VIN cache.
    return _Order(observation, vin or master_vin, code if valid_code else None, conflict)


async def _history(sessions, rows, now):
    vins = {row.vin for row in rows}
    plates = {plate for row in rows if (plate := validated_plate(row.number))}
    table = FleetOrderRow
    async with sessions() as session:
        # A report row can omit the number. Exact VINs in the 1C order index
        # can locate the current plate, after checking the whole plate history.
        plates.update(await session.scalars(
            select(table.plate).where(table.vin.in_(vins)).distinct()
        ))
        active = await load_active_fleet(session)
        owners = defaultdict(list)
        for plate, choices in active.cards.items():
            for car in choices:
                if car.vin in vins:
                    plates.add(plate)
                if car.base == "Alpha" and car.certificate:
                    owners[plate, car.certificate].append(car.code)
        targets = _current_plates_by_vin(active)
        estimated = await _register_estimates(session)
        statement = _register_rows().where(or_(table.plate.in_(plates), table.vin.in_(vins)))
        orders, unreadable = defaultdict(list), set()
        for row in await session.execute(statement):
            plate = _register_plate(row, targets)
            if row.partial:
                unreadable.add(plate)
                continue
            try:
                indexed = _order(row, owners, now, estimated=estimated, current=active.unique(plate))
            except ValueError:
                unreadable.add(plate)
                continue
            if indexed is not None:
                orders[plate].append(indexed)
    return active, orders, unreadable


def _vehicle_code(vin: str, cards: Counter, orders: list[_Order]) -> str | None:
    matching = [order for order in orders if order.vin == vin]
    if not matching or any(order.identity_conflict for order in matching):
        return None
    proven = {order.code for order in matching if order.code}
    if len(proven) > 1 or any(cards[code] != 1 for code in proven):
        return None
    if len(cards) == 1:
        code, count = next(iter(cards.items()))
        if count != 1:
            return None
    elif len(proven) == 1:
        code = next(iter(proven))
    else:
        return None
    if any(order.code == code and order.vin not in (None, vin) for order in orders):
        return None
    if len(cards) == 1:
        return code
    # Historical uniqueness evidence does not list every card checked. Each
    # other card from the current catalogue needs proof of its own VIN.
    competitors = cards.keys() - {code}
    known_vins = defaultdict(set)
    for order in orders:
        if order.code in competitors and order.vin and not order.identity_conflict:
            known_vins[order.code].add(order.vin)
    return code if all(cards[other] == 1 and len(known_vins[other]) == 1 for other in competitors) else None


def _odometer_issue(row, previous, exported, now, latest) -> str | None:
    measured = aware(row.measured_at) if row.measured_at is not None else None
    if measured and (measured > exported or now - measured > _REPORT_MAX_AGE):
        return "Время замера Драйвматики требует сверки."
    # The export only bounds the observation time from above. Its freshness
    # cannot prove when the vehicle's odometer was measured.
    upper_bound = measured or exported
    if not isinstance(row.mileage_km, int) or row.mileage_km <= 0:
        return "В отчёте нет положительного одометра."
    if upper_bound < latest.gps_from or row.mileage_km < latest.mileage:
        return "Одометр Драйвматики ниже или старше последнего пробега 1С."
    if measured == latest.measured_at and row.mileage_km != latest.mileage:
        return "Разные пробеги 1С и Драйвматики в один момент."
    if previous is not None and previous.mileage_km > 0:
        prior_export = aware(previous.exported_at)
        prior_measured = aware(previous.measured_at) if previous.measured_at else None
        if row.mileage_km < previous.mileage_km:
            return "Одометр уменьшился относительно предыдущего отчёта."
        if prior_measured and (prior_measured > prior_export or upper_bound < prior_measured):
            return "Порядок замеров в отчётах Драйвматики требует сверки."
        # When the preceding report has no clock, we can only bound jumps
        # between exports. Equal odometers are expected for idle vehicles.
        prior_bound = prior_measured or min(prior_export, upper_bound)
        if measured is not None and measured == prior_measured and row.mileage_km != previous.mileage_km:
            return "Разные показания Драйвматики за один момент."
        if suspicious_growth(prior_bound, previous.mileage_km, upper_bound, row.mileage_km):
            return "Неправдоподобный скачок одометра между отчётами Драйвматики."
    if suspicious_growth(latest.measured_at, latest.mileage, upper_bound, row.mileage_km):
        return "Неправдоподобный скачок одометра после последнего заказа 1С."
    return None


def _odometer_history_issue(row, samples, exported, now, checkpoints, service_at) -> str | None:
    previous = None
    conflict = None
    samples = iter(samples)
    for sample in samples:
        if sample.exported_at >= exported:
            break
        upper_bound = aware(sample.measured_at) if sample.measured_at else sample.exported_at
        # A reading in an earlier file was already observable by its export
        # time. A lower, later 1C reading cannot be hidden by today's growth.
        following = next((point for point in checkpoints
                          if point.measured_at >= max(service_at, upper_bound)), None)
        if following and sample.mileage_km > following.mileage:
            # Show the closest contradictory export, not an arbitrary older one.
            conflict = (f"В выгрузке Драйвматики от {sample.exported_at.astimezone(MOSCOW):%d.%m.%Y %H:%M} МСК "
                        f"уже было {sample.mileage_km} км, а в последующей записи 1С "
                        f"от {following.measured_at.astimezone(MOSCOW):%d.%m.%Y} — {following.mileage} км.")
        checkpoint = next((point for point in reversed(checkpoints) if point.gps_from <= upper_bound), None)
        if checkpoint and not _odometer_issue(sample, previous, sample.exported_at, sample.exported_at, checkpoint):
            previous = sample
    else:
        sample = None

    if conflict:
        return conflict
    if issue := _odometer_issue(row, previous, exported, now, checkpoints[-1]):
        return issue
    # A later partial export can disprove a reading in the selected complete
    # export. It supplies evidence for review, never a replacement odometer.
    previous = _Sample(exported, row.mileage_km, row.measured_at)
    if sample is not None:
        for later in (sample, *samples):
            upper_bound = aware(later.measured_at) if later.measured_at else later.exported_at
            checkpoint = next((point for point in reversed(checkpoints) if point.gps_from <= upper_bound), None)
            if checkpoint is None or _odometer_issue(later, previous, later.exported_at, now, checkpoint):
                return "Более свежий отчёт Драйвматики содержит спорный одометр."
            previous = later
    return None


def _reading(row, samples, exported, now, plate, cards, orders, unreadable,
             gearbox_intervals: GearboxIntervals | None = None) -> EngineReading:
    code = _vehicle_code(row.vin, cards, orders)
    if not code:
        return _review(plate, row.vin, "VIN не указывает однозначно на одну действующую карточку 1С.")
    if unreadable:
        return _review(plate, row.vin, "В журнале 1С есть заказ с несогласованными реквизитами.", code=code)
    matching = [o.observation for o in orders if o.vin == row.vin]
    latest_identity = max(o.at for o in matching)
    if any(
        o.observation.at >= latest_identity
        and (o.identity_conflict or (o.vin != row.vin and o.code in (None, code)))
        for o in orders
    ):
        return _review(plate, row.vin, "Свежий заказ 1С не подтверждает VIN машины.", code=code)
    history = _mileage_history(matching, now, [])
    accepted_ids = {reading.event_id for reading in history.readings}
    latest = history.readings[-1] if history.readings else None
    services, uncertain = _service_state(matching, latest.mileage if latest else 0, accepted_ids)
    unit = "engine" if gearbox_intervals is None else "gearbox"
    label = SERVICE_LABELS[unit]
    service = services.get(unit)
    if unit in uncertain:
        return _review(plate, row.vin, f"Последнее ТО {label} или его пробег требуют сверки.", code=code)
    if service is None or latest is None:
        return _review(plate, row.vin, f"В истории машины нет подтверждённого ТО {label}.", code=code)
    if any(
        o.observation.gps_from >= service.performed_at
        and (o.vin is None or o.identity_conflict)
        and (o.code in (None, code) or o.identity_conflict)
        and (unit in o.observation.performed or unit in o.observation.possible)
        for o in orders
    ):
        return _review(plate, row.vin, f"Принадлежность более нового ТО {label} требует сверки.", code=code)
    if any(
        o.at >= service.performed_at and (o.data_issue or (o.mileage and o.event_id not in accepted_ids))
        for o in matching
    ):
        return _review(plate, row.vin, f"Пробег по заказам после ТО {label} требует сверки.", code=code)
    issue = cycle_growth_issue(history.readings, service.event_id) or _odometer_history_issue(
        row, samples, exported, now, history.readings, service.performed_at,
    )
    if issue:
        return _review(plate, row.vin, issue, code=code)
    interval = None
    if gearbox_intervals is not None:
        interval = gearbox_intervals.get((plate, code))
        if interval is None:
            return _review(plate, row.vin, GEARBOX_INTERVAL_ISSUE, code=code)
    reading = EngineReading(_SOURCE, f"1c:{code}", plate, service.event_id, service.mileage,
                            interval_km=interval)
    if row.measured_at is not None:
        return replace(reading, current_km=row.mileage_km)
    reading = replace(reading, odometer_km=latest.mileage, odometer_at=latest.measured_at)
    # Neither a new XLSX nor an increase between exports dates the measurement.
    # Use only the independently proved lower bound, never the larger XLSX value.
    required = ENGINE_INTERVAL_KM + ALERT_OVERRUN_KM if interval is None else interval + 1
    if latest.mileage - service.mileage < required:
        return replace(reading, issue=(
            f"В Драйвматике {row.mileage_km} км, время замера неизвестно. "
            f"По 1С {latest.mileage} км, порог {service.mileage + required} км не подтверждён."
        ))
    return replace(reading, current_km=latest.mileage,
                   one_c_date=latest.measured_at.astimezone(MOSCOW).date().isoformat())


async def collect_drivematics_with_coverage(
    sessions: async_sessionmaker[AsyncSession],
    now: datetime,
    *,
    report_sessions: async_sessionmaker[AsyncSession] | None = None,
    not_before: datetime | None = None,
    deadline: datetime | None = None,
    database: Path | None = None,
    gearbox_intervals: GearboxIntervals | None = None,
) -> tuple[list[EngineReading], ExportCoverage]:
    """Pick one eligible report and reconcile it against VIN-scoped 1C history."""
    now = _cutoff(now)
    if not_before is not None and not_before.utcoffset() is None:
        raise ValueError("Для начала выгрузки Драйвматики нужен часовой пояс")
    if deadline is not None and deadline.utcoffset() is None:
        raise ValueError("Для окончания выгрузки Драйвматики нужен часовой пояс")
    try:
        snapshot = await _report(report_sessions or sessions, now, not_before, deadline, database)
    except (SQLAlchemyError, SQLiteError) as exc:
        raise SourceUnavailable("Не удалось прочитать отчёт Драйвматики.") from exc
    rows = snapshot.rows
    try:
        active, orders, unreadable = await _history(sessions, rows, now)
    except SQLAlchemyError as exc:
        raise SourceUnavailable("Не удалось прочитать историю заказов 1С.") from exc

    plates_by_vin = defaultdict(set)
    for plate, choices in active.cards.items():
        for car in choices:
            if car.vin:
                plates_by_vin[car.vin].add(plate)
    for plate, history in orders.items():
        # A previous owner of a reissued plate cannot override today's VIN.
        for order in history:
            if not order.vin or order.identity_conflict:
                continue
            if any(car.vin == order.vin or (not car.vin and car.code == order.code)
                   for car in active.cards.get(plate, ())):
                plates_by_vin[order.vin].add(plate)
    plates = {}
    for row in rows:
        candidates = plates_by_vin[row.vin]
        if row.number:
            plates[row.vin] = validated_plate(row.number)
        else:
            plates[row.vin] = next(iter(candidates)) if len(candidates) == 1 else None
    counts = Counter(plate for plate in plates.values() if plate)
    evidence = set()
    if database is not None:
        try:
            cutoff = min(now, deadline) if deadline is not None else now
            saved_evidence = await to_thread(list_odometer_evidence, database, before=cutoff)
            evidence = {(item.vin, item.plate, f"1c:{item.vehicle_code}") for item in saved_evidence}
        except (SQLiteError, ValueError):
            _LOG.warning("Не удалось прочитать ручную сверку одометров Драйвматики.")
    result = []
    for index, row in enumerate(rows, start=1):
        vin = row.vin
        plate = plates[vin]
        if normalize_order_vin(vin) != vin:
            result.append(_review(
                plate or "VIN не определён", f"invalid:{row.report_id}:{index}",
                "VIN в отчёте требует ручной сверки.",
            ))
        elif snapshot.expected is not None and vin not in snapshot.expected:
            result.append(_review(plate or vin, vin, "VIN вне подтверждённого состава Драйвматики."))
        elif not plate:
            result.append(_review(vin, vin, "Госномер в отчёте отсутствует или требует ручной сверки."))
        elif counts[plate] > 1 or plates_by_vin[vin] - {plate}:
            result.append(_review(plate, vin, "VIN и госномер указывают на разные машины."))
        elif plate in active.conflicts:
            result.append(_review(plate, vin, "Противоречие между актуальными карточками 1С."))
        elif plate not in active.cards:
            result.append(_review(plate, vin, "В актуальных справочниках 1С нет карточки с этим госномером."))
        else:
            choices = active.cards[plate]
            if len(choices) == 1 and not choices[0].vin and not any(
                o.vin == vin and o.code == choices[0].code and not o.identity_conflict for o in orders.get(plate, ())
            ):
                result.append(_review(plate, vin, "VIN не подтверждён действующей карточкой 1С или её СТС."))
                continue
            vehicle = _reading(
                row, snapshot.history.get(vin, []), snapshot.coverage.exported_at, now, plate,
                Counter(car.code for car in choices), orders.get(plate, []), plate in unreadable,
                gearbox_intervals,
            )
            if any(car.vin and car.vin != vin and vehicle.vehicle_key == f"1c:{car.code}" for car in choices):
                vehicle = _review(plate, vin, "VIN отчёта расходится с актуальной карточкой 1С.")
            if vehicle.issue and (vin, plate, vehicle.vehicle_key) in evidence:
                vehicle = replace(
                    vehicle, issue=f"{vehicle.issue} Ручная сверка одометра сохранена отдельной записью.",
                )
            result.append(vehicle)
    return result, snapshot.coverage


async def collect_drivematics(
    sessions: async_sessionmaker[AsyncSession],
    now: datetime,
    *,
    report_sessions: async_sessionmaker[AsyncSession] | None = None,
    not_before: datetime | None = None,
) -> list[EngineReading]:
    result, _ = await collect_drivematics_with_coverage(
        sessions, now, report_sessions=report_sessions, not_before=not_before,
    )
    return result
