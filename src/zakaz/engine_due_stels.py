"""Read the daily STELS fleet and substantiate engine service decisions with 1C."""

import math
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from zakaz.active_fleet import load_active_fleet
from zakaz.maintenance_source import ReadingHistory, load_mileage_readings
from zakaz.mileage_daily import DAY, MSK
from zakaz.mileage_day import day_bounds
from zakaz.mileage_fleet import (
    GPS_BINDING_ISSUE,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsRosterRun,
    current_gps_start,
    has_stels_binding_evidence,
    has_stels_track_history,
)
from zakaz.mileage_ledger import MileageLedger
from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.service import aware
from zakaz.service_progress import service_cycle
from zakaz.stels_binding_trust import (
    binding_identities,
    binding_identity_issue,
    gps_period_has_proof,
)
from zakaz.stels_identity_cache import load_stels_identity_run
from zakaz.stels_observation import last_observations, observed_proof
from zakaz.stels_recovery import load_recovery, measured_path

from .engine_due import (
    ALERT_OVERRUN_KM,
    ENGINE_INTERVAL_KM,
    GEARBOX_INTERVAL_ISSUE,
    EngineReading,
    GearboxIntervals,
    SourceUnavailable,
)

_DAILY_STATUSES = {"tracked", "partial", "reading_review", "awaiting_reading", "stels_error"}


def _present(vehicle, binding, checked, day):
    if binding is not None:
        return binding.seen_at is not None and aware(binding.seen_at) == checked
    # Before roster membership was recorded, only an unambiguous currently listed
    # tracker could complete a projection. The old row still proves membership.
    return vehicle.through == day and vehicle.status in _DAILY_STATUSES and bool(vehicle.uid)


def _completed_run(vehicles, marker, now, day):
    today = day_bounds(day)[1]
    if marker is not None:
        completed = aware(marker.checked_at)
        if any(aware(vehicle.checked_at) > completed for vehicle, _ in vehicles):
            raise SourceUnavailable("Суточный сбор СТЕЛС ещё выполняется")
    else:
        ticks = {aware(vehicle.checked_at) for vehicle, _ in vehicles}
        if (len(ticks) != 1 or any(binding is not None for _, binding in vehicles)
                or any(vehicle.status != "binding_review"
                       and (vehicle.status not in _DAILY_STATUSES or vehicle.through != day)
                       for vehicle, _ in vehicles)):
            raise SourceUnavailable("Нет завершённого суточного сбора СТЕЛС")
        completed = ticks.pop()
    if not today <= completed <= now:
        raise SourceUnavailable("Суточный сбор СТЕЛС сегодня ещё не обновлялся")
    return completed


def _binding_keys(plate, uid, code):
    return (("plate", plate), ("uid", uid), ("code", card_code(code or "")))


def _confirmed_binding_period(vehicle, evidence, marker, now, card, claims, periods):
    start = current_gps_start(vehicle, evidence, marker, now)
    if start is None or vehicle.uid in marker.unregistered_uids:
        return None
    keys = _binding_keys(vehicle.plate, vehicle.uid, vehicle.vehicle_code)
    plate_key, uid_key, code_key = keys
    if claims[uid_key] != 1 or claims[code_key] != 1:
        return None
    for period in periods.get(plate_key, ()):
        if (period.valid_to is None and aware(period.valid_from) == start and period.uid == vehicle.uid
                and card_code(period.vehicle_code) == card.code and period.basis.strip()):
            break
    else:
        return None
    # A previous period ending exactly when this one starts does not overlap.
    for key in keys:
        for other in periods.get(key, ()):
            if other is period:
                continue
            if other.valid_to is None or aware(other.valid_to) > max(start, aware(other.valid_from)):
                return None
    return period


async def _registry(sessions, now, day):
    async with sessions() as session:
        marker = None
        has_evidence = await has_stels_binding_evidence(session)
        if has_evidence:
            query = select(MileageVehicle, StelsBindingEvidence).outerjoin(StelsBindingEvidence)
            vehicles = (await session.execute(query.order_by(MileageVehicle.plate))).all()
            marker = await session.get(StelsRosterRun, 1)
        else:
            query = select(MileageVehicle).order_by(MileageVehicle.plate)
            vehicles = [(vehicle, None) for vehicle in await session.scalars(query)]
        if not vehicles and not (marker and marker.unregistered_uids):
            raise SourceUnavailable("Нет результатов суточного сбора СТЕЛС")
        completed = _completed_run(vehicles, marker, now, day)
        identity_run = await load_stels_identity_run(session)
        if identity_run is not None and (marker is None or aware(identity_run.checked_at) > completed):
            raise SourceUnavailable("Суточный сбор СТЕЛС ещё выполняется")
        unregistered = set(marker.unregistered_uids) if marker else set()
        identity_records = await binding_identities(session)
        observed = await last_observations(session)
        periods = defaultdict(list)
        if has_evidence and await has_stels_track_history(session):
            for period in await session.scalars(select(StelsBindingPeriod)):
                for key in _binding_keys(period.plate, period.uid, period.vehicle_code):
                    periods[key].append(period)
        claims = Counter(
            key for vehicle, _ in vehicles
            for key in _binding_keys(vehicle.plate, vehicle.uid, vehicle.vehicle_code)
        )
        uid_counts = Counter(vehicle.uid for vehicle, _ in vehicles if vehicle.uid in unregistered)
        covered_unregistered = set()
        registry = []
        active = await load_active_fleet(session, suffix_at=now)
        for vehicle, binding in vehicles:
            plate = vehicle.plate
            checked = aware(vehicle.checked_at)
            card = active.unique(plate)
            matches = identity_records.get((plate, vehicle.uid, card_code(vehicle.vehicle_code or "")), ())
            identity = matches[0] if len(matches) == 1 else None
            if (identity is not None and identity.paused_at is not None and uid_counts[vehicle.uid] == 1
                    and vehicle.status == "binding_review" and checked == completed
                    and binding is not None and binding.seen_at is None):
                if card is None:
                    # The current roster covers this tracker under its UID below.
                    continue
                covered_unregistered.add(vehicle.uid)
            inferred_from_suffix = bool(identity and identity.source == "stels_vin_suffix" and identity.paused_at is None)
            reading = EngineReading("stels", f"1c:{card.code}" if card else f"stels:{plate}", plate,
                                    requires_vehicle_evidence=inferred_from_suffix)
            gps_start = None
            if checked != completed:
                reading = replace(reading, issue="Просрочен суточный сбор СТЕЛС")
            elif not _present(vehicle, binding, checked, day):
                reading = replace(reading, issue="Машина не подтверждена в актуальном списке СТЕЛС")
            elif plate in active.conflicts:
                reading = replace(reading, issue="Противоречие между актуальными карточками 1С")
            elif plate not in active.cards and validated_plate(plate) == plate:
                reading = replace(reading, issue="В актуальных справочниках 1С нет карточки с этим госномером")
            elif card and card.vin and identity and identity.vin != card.vin:
                reading = replace(reading, issue="VIN привязки СТЕЛС расходится с текущей карточкой 1С")
            elif (validated_plate(plate) != plate or card is None
                  or (vehicle.vehicle_code is not None and card_code(vehicle.vehicle_code) != card.code)):
                reading = replace(reading, issue="Требуется сверка карточки машины в 1С")
            else:
                period = _confirmed_binding_period(vehicle, binding, marker, now, card, claims, periods)
                if period is None:
                    # Card identity has passed the checks above. A missing tracker period
                    # must not suppress a separately identified 1C odometer.
                    reading = replace(reading, issue=GPS_BINDING_ISSUE, one_c_only=True)
                elif (proof := observed_proof(period, observed.get(plate), card, checked)) is None:
                    reading = replace(reading, issue=GPS_BINDING_ISSUE)
                elif issue := binding_identity_issue(proof, matches, card, active, checked, now):
                    reading = replace(reading, issue=issue)
                elif gps_period_has_proof(proof, matches):
                    gps_start = aware(period.valid_from)
            registry.append((vehicle, gps_start, reading))
        if marker:
            for uid in marker.unregistered_uids:
                if uid in covered_unregistered:
                    continue
                suffix = "".join(char for char in uid if char.isascii() and char.isalnum())[-8:]
                plate = f"Трекер …{suffix}" if suffix else "Трекер без госномера"
                reading = EngineReading("stels", f"stels:uid:{uid}", plate,
                                        issue="У трекера СТЕЛС нет распознаваемого госномера")
                registry.append((None, None, reading))
    return registry, completed, has_evidence, marker


async def _check_tick(sessions, completed, has_evidence, had_marker):
    async with sessions() as session:
        latest = await session.scalar(select(func.max(MileageVehicle.checked_at)))
        marker = await session.get(StelsRosterRun, 1) if has_evidence else None
        identity_run = await load_stels_identity_run(session)
        if ((latest is not None and aware(latest) > completed)
                or (marker is not None and aware(marker.checked_at) != completed)
                or (marker is None and had_marker)
                or (identity_run is not None and aware(identity_run.checked_at) > completed)):
            raise SourceUnavailable("Суточный сбор СТЕЛС обновился во время расчёта")


async def _calculate(ledger, vehicle, gps_start, reading, history, day,
                     gearbox_intervals: GearboxIntervals | None = None, *, recovery=None):
    unit = "engine" if gearbox_intervals is None else "gearbox"
    cycle = service_cycle(history, unit, require_identity=reading.requires_vehicle_evidence or reading.one_c_only)
    if isinstance(cycle, str):
        return replace(reading, issue=reading.issue or cycle)
    service, base = cycle.service, cycle.odometer
    reading = replace(reading, service_id=service.event_id, service_km=service.mileage,
                      odometer_km=base.mileage, odometer_at=base.measured_at)
    if reading.one_c_only:
        return reading
    reading = replace(reading, current_km=base.mileage)
    if gearbox_intervals is None:
        threshold = service.mileage + ENGINE_INTERVAL_KM + ALERT_OVERRUN_KM
    else:
        interval = gearbox_intervals.get((reading.plate, reading.vehicle_key.removeprefix("1c:")))
        if interval is None:
            return replace(reading, issue=GEARBOX_INTERVAL_ISSUE)
        reading = replace(reading, interval_km=interval)
        threshold = service.mileage + interval + 1
    cutoff = day_bounds(day)[1]
    if base.mileage >= threshold:
        return replace(reading, one_c_date=base.measured_at.astimezone(MSK).date().isoformat())
    if base.gps_from >= cutoff:
        return reading
    if gps_start is None:
        return replace(reading, issue="Нет подтверждения привязки на период расчёта GPS")
    if vehicle.through != day:
        return replace(reading, issue="Пробег СТЕЛС не рассчитан за последние завершённые сутки")

    if gps_start >= cutoff and not recovery:
        return replace(reading, issue="После подтверждения привязки ещё нет завершённых суток GPS",
                       gps_gaps=((base.gps_from, cutoff),))
    span = await measured_path(ledger, vehicle.plate, vehicle.uid, base.gps_from, cutoff, gps_start,
                               recovery=recovery, horizon=cutoff)
    complete = not (span.missing_days or span.partial_days or vehicle.status == "stels_error")
    reading = replace(reading, gps_km=span.km if span.segments else None, gps_gaps=span.gaps, gps_complete=complete)
    if span.segments and math.isfinite(span.km) and span.km >= 0:
        estimated_km = base.mileage + math.floor(span.km)
        if complete or estimated_km >= threshold:
            return replace(reading, current_km=estimated_km, estimated=True)
    return replace(reading, issue="Недостаточно данных GPS после последнего замера одометра")


async def collect_stels(sessions, now: datetime, *, gearbox_intervals: GearboxIntervals | None = None
                        ) -> list[EngineReading]:
    if now.utcoffset() is None:
        raise ValueError("Для расчёта СТЕЛС нужно время с часовым поясом")
    day = now.astimezone(MSK).date() - DAY
    try:
        registry, completed, has_evidence, marker = await _registry(sessions, now, day)
        codes = {reading.plate: reading.vehicle_key.removeprefix("1c:")
                 for _, _, reading in registry if not reading.issue or reading.one_c_only}
        histories = await load_mileage_readings(sessions, now=now, vehicle_codes=codes)
        ledger = MileageLedger(sessions)
        recovery = await load_recovery(sessions, now)
        empty_history = ReadingHistory((), ())
        readings = []
        for vehicle, gps_start, reading in registry:
            if reading.issue is None or reading.one_c_only:
                reading = await _calculate(ledger, vehicle, gps_start, reading,
                                           histories.get(vehicle.plate, empty_history), day, gearbox_intervals,
                                           recovery=recovery.get(vehicle.plate))
            readings.append(reading)
        await _check_tick(sessions, completed, has_evidence, marker is not None)
        if recovery and recovery != await load_recovery(sessions, now):
            raise SourceUnavailable("За время расчёта изменились подтверждения установки СТЕЛС")
        return readings
    except SQLAlchemyError as exc:
        raise SourceUnavailable("Не удалось прочитать суточный реестр СТЕЛС или документы 1С") from exc
