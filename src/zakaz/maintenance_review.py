"""Review odometer discrepancies and rank exact 1C orders for selective reading."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from zakaz.active_fleet import load_active_fleet
from zakaz.drivematics_store import DrivematicsReadingRow, DrivematicsReportRow
from zakaz.engine_due import ALERT_OVERRUN_KM, ENGINE_INTERVAL_KM
from zakaz.maintenance_source import (
    _ORDER,
    _current_plates_by_vin,
    _cutoff,
    _mileage_history,
    _mileage_issue,
    _Observation,
    _register_estimates,
    _register_observation,
    _register_plate,
    _register_rows,
)
from zakaz.mileage_fleet import MileageVehicle
from zakaz.mileage_trust import suspicious_growth
from zakaz.one_c_search import OrderCandidate, validated_plate
from zakaz.order_vin import normalize_order_vin
from zakaz.service import aware
from zakaz.storage import FleetOrderRow

_MOSCOW = ZoneInfo("Europe/Moscow")
_MAX_REPORT_AGE = timedelta(hours=26)
_MAX_TRACKER_AGE = timedelta(hours=36)


@dataclass(frozen=True)
class OrderAnomaly:
    plate: str
    number: str
    raw_date: str
    mileage: int | None
    issue: str
    measured_at: datetime | None = None
    day_only: bool = False


@dataclass(frozen=True)
class OdometerDiscrepancy:
    plate: str
    vin: str
    odometer_km: int
    measured_at: datetime | None
    order: OrderCandidate
    order_mileage: int


@dataclass(frozen=True)
class MaintenanceReview:
    report_name: str | None
    exported_at: datetime | None
    lower_odometers: tuple[OdometerDiscrepancy, ...]
    anomalies: tuple[OrderAnomaly, ...]


@dataclass(frozen=True)
class _IndexedOrder:
    order: OrderCandidate
    observation: _Observation
    vin: str | None
    has_current_composition: bool


async def _report(sessions, now):
    if sessions is None:
        return None, []
    async with sessions() as session:
        report = await session.scalar(select(DrivematicsReportRow)
                                      .where(DrivematicsReportRow.exported_at <= now)
                                      .order_by(DrivematicsReportRow.exported_at.desc()).limit(1))
        if report is None:
            return None, []
        rows = list(await session.scalars(select(DrivematicsReadingRow)
                                         .where(DrivematicsReadingRow.report_id == report.id)))
    return report, rows


async def _index_orders(sessions, *, plates=None, vins=()):
    table = FleetOrderRow
    q = _register_rows()
    indexed = defaultdict(list)
    malformed = []
    async with sessions() as session:
        targets = _current_plates_by_vin(await load_active_fleet(session))
        if plates is not None:
            vins = set(vins) | {vin for vin, plate in targets.items() if plate in plates}
            q = q.where(or_(table.plate.in_(plates), table.vin.in_(vins)))
        rows = (await session.execute(q)).all()
        estimated = await _register_estimates(session)
    for row in rows:
        try:
            observation = _register_observation(row[:5], estimated=estimated)
        except (ValueError, OverflowError):
            observation = None
        if observation is None:
            raw_mileage = None
            try:
                raw_mileage = _ORDER.validate_json(row[3]).mileage
            except ValueError:
                pass
            malformed.append(OrderAnomaly(*row[:3], raw_mileage, "некорректная дата или реквизиты заказа"))
            continue
        if observation.pilot or row.partial:
            continue
        order = _ORDER.validate_json(row[3])
        evidence = row.vehicle_match_evidence if isinstance(row.vehicle_match_evidence, dict) else {}
        vin = normalize_order_vin(row.vin) if not row.vin_conflict and evidence.get("status") != "revoked" else None
        plate = _register_plate(row, targets) if vin else row.plate
        # Group by today's car, but open the document using its original key.
        indexed[plate].append(_IndexedOrder(order, observation, vin, row.snapshot is not None))
    for rows in indexed.values():
        rows.sort(key=lambda entry: (entry.observation.at, entry.order.number), reverse=True)
    return indexed, malformed


def _report_orders(readings, indexed):
    plates_by_vin = defaultdict(set)
    for plate, rows in indexed.items():
        for entry in rows:
            if entry.vin:
                plates_by_vin[entry.vin].add(plate)
    for reading in readings:
        if normalize_order_vin(reading.vin) != reading.vin:
            continue
        matching = plates_by_vin[reading.vin]
        if len(matching) != 1:
            continue
        plate = next(iter(matching))
        if validated_plate(reading.number) not in (None, plate):
            continue
        yield plate, reading, [entry for entry in indexed[plate] if entry.vin == reading.vin]


def _usable_order(entry, now):
    obs = entry.observation
    return not obs.data_issue and obs.gps_from <= now and obs.mileage is not None and obs.mileage > 0


async def load_maintenance_review(order_sessions, report_sessions, *, now: datetime) -> MaintenanceReview:
    """Compare raw same-VIN readings and report anomalies without altering the inputs."""
    now = _cutoff(now)
    report, readings = await _report(report_sessions, now)
    indexed, anomalies = await _index_orders(order_sessions)
    deltas = []
    for plate, reading, entries in _report_orders(readings, indexed):
        latest = next((entry for entry in entries if _usable_order(entry, now)), None)
        if latest and 0 < reading.mileage_km < latest.observation.mileage:
            deltas.append(OdometerDiscrepancy(plate, reading.vin, reading.mileage_km, reading.measured_at,
                                              latest.order, latest.observation.mileage))

    for plate, entries in indexed.items():
        # Keep chronology within a known VIN. Unknown histories are only comparable
        # on plates that did not have competing VINs in this source.
        per_vin = defaultdict(list)
        known_vins = {entry.vin for entry in entries if entry.vin}
        for entry in entries:
            obs = entry.observation
            issue = obs.data_issue
            if not issue and obs.at > now:
                issue = "дата заказа позднее среза"
            elif not issue and not obs.mileage and "engine" in (obs.possible | obs.performed):
                issue = "у возможного ТО отсутствует пробег"
            if issue:
                anomalies.append(OrderAnomaly(plate, entry.order.number, entry.order.date, obs.mileage, issue,
                                              obs.at, obs.day_only))
            if entry.vin or len(known_vins) <= 1:
                group = entry.vin or next(iter(known_vins), None)
                per_vin[group].append(entry)
        for group in per_vin.values():
            evidences = _mileage_history([entry.observation for entry in group if not entry.observation.data_issue],
                                         now, [])
            by_key = {(entry.observation.event_id, entry.observation.at): entry for entry in group}
            for previous, point in pairwise(evidences.readings):
                if suspicious_growth(previous.measured_at, previous.mileage, point.gps_from, point.mileage):
                    entry = by_key[point.event_id, point.measured_at]
                    anomalies.append(OrderAnomaly(
                        plate, entry.order.number, entry.order.date, point.mileage,
                        f"необъяснимый скачок с {previous.mileage} км", point.measured_at, point.day_only,
                    ))
            for problem in evidences.reading_issues:
                entry = by_key[problem.event_id, problem.measured_at]
                obs = entry.observation
                anomalies.append(OrderAnomaly(plate, entry.order.number, entry.order.date, obs.mileage,
                                              problem.reason, obs.at, obs.day_only))
    return MaintenanceReview(report.source_name if report else None, aware(report.exported_at) if report else None,
                             tuple(sorted(deltas, key=lambda row: (row.plate, row.vin))),
                             tuple(sorted(set(anomalies), key=lambda row: (row.plate, row.number, row.raw_date, row.issue))))


def format_maintenance_review(review: MaintenanceReview, *, anomaly_limit: int | None = 40) -> str:
    lines = ["Сверка одометра Драйвматики с 1С"]
    if review.exported_at:
        lines.append(f"{review.report_name} · экспорт {review.exported_at.astimezone(_MOSCOW).isoformat()}")
    else:
        lines.append("Сохранённая выгрузка отсутствует.")
    lines.append(f"Одометр ниже 1С у {len(review.lower_odometers)} VIN.")
    for row in review.lower_odometers:
        clock = aware(row.measured_at).astimezone(_MOSCOW).isoformat() if row.measured_at else "время замера отсутствует"
        lines.append(f"{row.plate} · VIN {row.vin} · XLSX {row.odometer_km} км ({clock}) · "
                     f"1С №{row.order.number} от {row.order.date}, {row.order_mileage} км · "
                     f"разница {row.odometer_km - row.order_mileage:+d} км")
    lines.append(f"Аномалии реестра 1С · {len(review.anomalies)}")
    ordered = sorted(review.anomalies, key=lambda row: (
        "дата заказа" not in row.issue, "скачок" not in row.issue, -(row.mileage or 0),
    ))
    for row in ordered[:anomaly_limit]:
        mileage = f"{row.mileage} км" if row.mileage is not None else "без пробега"
        clock = " · время в пределах дня не известно" if row.day_only else ""
        lines.append(f"{row.plate} · №{row.number} · {row.raw_date} · {mileage} · {row.issue}{clock}")
    if anomaly_limit is not None and len(review.anomalies) > anomaly_limit:
        lines.append(f"Остальные записи в ведомости: {len(review.anomalies) - anomaly_limit}.")
    return "\n".join(lines)


def _needed_document(entries, current, now):
    eligible = [entry for entry in entries if entry.observation.at <= now and not entry.observation.data_issue]
    latest = next((entry for entry in eligible
                   if "engine" in (entry.observation.possible | entry.observation.performed)), None)
    if (latest is None or latest.has_current_composition
            or ("engine" in latest.observation.performed and latest.observation.mileage)):
        return None
    checkpoint = next((entry.observation.mileage for entry in eligible if _usable_order(entry, now)), None)
    if current is None:
        current = checkpoint
    elif checkpoint is not None and checkpoint > current:
        return None
    older = next((entry for entry in eligible
                  if "engine" in entry.observation.performed and _usable_order(entry, now)), None)
    baseline = older.observation.mileage if older else latest.observation.mileage
    if not baseline or current is None or current - baseline < ENGINE_INTERVAL_KM + ALERT_OVERRUN_KM:
        return None
    return latest


async def pending_maintenance_orders(order_sessions, report_sessions=None, *,
                                     now: datetime) -> tuple[OrderCandidate, ...]:
    """Select the latest unresolved exact order per active vehicle with a possible due result."""
    now = _cutoff(now)
    report, readings = await _report(report_sessions, now)
    if report is None or now - aware(report.exported_at) > _MAX_REPORT_AGE:
        readings = []
    async with order_sessions() as session:
        stels = set(await session.scalars(select(MileageVehicle.plate).where(
            MileageVehicle.uid.is_not(None), MileageVehicle.checked_at.between(now - _MAX_TRACKER_AGE, now),
        )))
        active = await load_active_fleet(session)
    plates = stels | {plate for row in readings if (plate := validated_plate(row.number))}
    vins = {row.vin for row in readings if normalize_order_vin(row.vin) == row.vin}
    if not plates and not vins:
        return ()
    indexed, _ = await _index_orders(order_sessions, plates=plates, vins=vins)
    needed = {}
    for plate, reading, entries in _report_orders(readings, indexed):
        if active.unique(plate) is not None and not _mileage_issue(reading.mileage_km) and reading.mileage_km > 0:
            # A later unassigned row may change the result, but cannot select an
            # original for a VIN until the identity has been confirmed.
            if entries and entries[0] == indexed[plate][0]:
                if item := _needed_document(entries, reading.mileage_km, now):
                    needed[plate] = item
    for plate in stels:
        entries = indexed.get(plate, ())
        if active.unique(plate) is not None and len({entry.vin for entry in entries if entry.vin}) <= 1:
            if item := _needed_document(entries, None, now):
                needed[plate] = item
    return tuple(entry.order for entry in sorted(needed.values(), key=lambda entry: (
        entry.observation.at, entry.order.plate, entry.order.number,
    ), reverse=True))
