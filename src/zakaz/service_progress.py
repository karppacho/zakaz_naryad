"""What 1C confirms since each service, separately from any later GPS estimate."""
from dataclasses import dataclass
from datetime import datetime
from math import floor

from zakaz.engine_due import SERVICE_LABELS, ServiceUnit
from zakaz.fleet_store import HistoryStore
from zakaz.maintenance_source import MileageReading, ReadingHistory, load_mileage_readings
from zakaz.mileage_fleet import ROSTER_MAX_AGE
from zakaz.mileage_trust import cycle_growth_issue
from zakaz.telematics_schedule import MOSCOW

REGISTER_ISSUE = "Для пробега после ТО нужен свежий полный журнал 1С."


async def vehicle_history(
    sessions, plate: str, code: str, *, now: datetime, as_of: datetime,
) -> tuple[ReadingHistory | None, bool]:
    """An old extract can document one reading, but cannot rule out a later service."""
    store = HistoryStore(sessions)
    register = await store.register_time(require_complete=True)
    data = await load_mileage_readings(sessions, now=as_of, vehicle_codes={plate: code})
    current = (register is not None and register.utcoffset() is not None
               and now - ROSTER_MAX_AGE <= register <= now
               and register == await store.register_time(require_complete=True))
    return data.get(plate), current


@dataclass(frozen=True)
class ServiceCycle:
    service: MileageReading
    odometer: MileageReading

    @property
    def confirmed_km(self) -> int:
        return self.odometer.mileage - self.service.mileage


def service_cycle(history: ReadingHistory, unit: ServiceUnit, *, require_identity: bool) -> ServiceCycle | str:
    """The last repair can advance the odometer, never the date of the other unit's service."""
    if history.review:
        return history.review[0]
    label = SERVICE_LABELS[unit]
    if unit in history.uncertain_services:
        return f"Требуется сверка последнего ТО {label} в 1С"
    service = next((point for point in reversed(history.readings) if unit in point.services), None)
    if service is None:
        return f"В 1С нет подтверждённого ТО {label} с пробегом"
    if issue := cycle_growth_issue(history.readings, service.event_id):
        return issue
    latest = history.readings[-1]
    if require_identity and not (service.vehicle_verified and latest.vehicle_verified):
        return "Госномера недостаточно для подтверждения ТО и пробега этой машины в 1С"
    if latest.mileage < service.mileage:
        return "Показание одометра меньше пробега при ТО"
    return ServiceCycle(service, latest)


def service_summary(history: ReadingHistory, *, require_identity: bool, estimate_km: int | None = None) -> dict:
    """Only an estimate covering all time after the last odometer is a total."""
    result = {}
    for unit in SERVICE_LABELS:
        cycle = service_cycle(history, unit, require_identity=require_identity)
        if isinstance(cycle, str):
            result[unit] = dict(service_at=None, service_km=None, later_order=None, confirmed_since_service_km=None,
                                estimated_since_service_km=None, reason=cycle)
            continue
        service = cycle.service
        result[unit] = dict(
            service_at=service.measured_at, service_km=service.mileage,
            later_order=cycle.odometer.gps_from > service.gps_from,
            confirmed_since_service_km=cycle.confirmed_km,
            estimated_since_service_km=None if estimate_km is None else estimate_km - service.mileage,
            reason=None,
        )
    return result


def confirmed_lines(history: ReadingHistory, *, require_identity: bool) -> list[str]:
    if not history.readings or history.review:
        return []
    lines = []
    stamp = history.readings[-1].measured_at.astimezone(MOSCOW)
    for unit, label in SERVICE_LABELS.items():
        cycle = service_cycle(history, unit, require_identity=require_identity)
        if isinstance(cycle, ServiceCycle):
            service = cycle.service
            suffix = "" if cycle.odometer.gps_from > service.gps_from else " Более позднего показания 1С нет."
            lines.append(f"ТО {label}: {service.measured_at.astimezone(MOSCOW):%d.%m.%Y}, {service.mileage} км. "
                         f"По 1С после ТО на {stamp:%d.%m.%Y}: {cycle.confirmed_km} км.{suffix}")
        elif unit in history.uncertain_services or any(unit in r.services for r in history.readings):
            lines.append(f"ТО {label}: {cycle}.")
    return lines


def estimated_lines(history: ReadingHistory, gps_km: float, *, require_identity: bool) -> list[str]:
    """Only for complete coverage following the latest documented reading."""
    estimate = history.readings[-1].mileage + floor(gps_km)
    summary = service_summary(history, require_identity=require_identity, estimate_km=estimate)
    return [f"После ТО {SERVICE_LABELS[unit]} с учётом GPS (оценка): {cycle['estimated_since_service_km']} км."
            for unit, cycle in summary.items() if not cycle["reason"]]
