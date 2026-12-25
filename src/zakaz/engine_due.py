"""Engine service decisions shared by the two telematics fleets."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from zakaz.drivematics_roster import ExportCoverage
from zakaz.telematics_schedule import MOSCOW

ENGINE_INTERVAL_KM = 10_000
ALERT_OVERRUN_KM = 150
REGISTER_MAX_AGE = timedelta(hours=26)
SOURCE_NAMES = {"drivematics": "Драйвматика", "stels": "СТЕЛС"}
ServiceUnit = Literal["engine", "gearbox"]
SERVICE_LABELS: dict[ServiceUnit, str] = {"engine": "ДВС", "gearbox": "КПП"}
GearboxIntervals = dict[tuple[str, str], int]
GEARBOX_INTERVAL_ISSUE = "Требуется подтверждённая комплектация 1С и интервал ТО КПП"
_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


class SourceUnavailable(Exception):
    """A source failed before it could return its roster. Use a public-safe reason."""


@dataclass(frozen=True)
class EngineReading:
    source: str
    vehicle_key: str
    plate: str
    service_id: str | None = None
    service_km: int | None = None
    current_km: int | None = None
    estimated: bool = False
    issue: str | None = None
    interval_km: int | None = None
    one_c_date: str | None = None  # ISO date of the independent odometer, not the export.
    requires_vehicle_evidence: bool = False
    # Decision value (current_km) can be an estimate; never erase the actual 1C reference.
    odometer_km: int | None = None
    odometer_at: datetime | None = None
    gps_km: float | None = None
    gps_complete: bool = False
    gps_gaps: tuple[tuple[datetime, datetime], ...] = ()
    # An identified 1C card without a proved GPS period: show the dated minimum, never invite.
    one_c_only: bool = False

    @property
    def confirmed_since_service_km(self) -> int | None:
        if self.odometer_km is None or self.service_km is None or self.odometer_km < self.service_km:
            return None
        return self.odometer_km - self.service_km


@dataclass(frozen=True)
class EngineAlert:
    source: str
    vehicle_key: str
    plate: str
    service_id: str
    service_km: int
    current_km: int
    overrun_km: int
    action: Literal["invite", "verify"]
    unit: ServiceUnit = "engine"
    interval_km: int = ENGINE_INTERVAL_KM
    one_c_date: str | None = None


@dataclass
class EngineDigest:
    alerts: tuple[EngineAlert, ...]
    coverage: dict[str, tuple[int, int]]
    errors: dict[str, str]
    review: list[tuple[str, str, str]] = field(default_factory=list)
    drivematics: ExportCoverage | None = None
    register_at: datetime | None = None


def evaluate(readings: list[EngineReading], errors: dict[str, str], *, unit: ServiceUnit = "engine") -> EngineDigest:
    identities = Counter(row.vehicle_key for row in readings)
    plates = Counter(row.plate for row in readings if row.plate)
    totals = Counter(row.source for row in readings)
    unresolved = Counter()
    alerts = []
    review = []
    for row in readings:
        issue = row.issue
        interval = ENGINE_INTERVAL_KM if unit == "engine" else row.interval_km
        if identities[row.vehicle_key] > 1:
            issue = "Карточка машины повторяется в списках телематики"
        elif not issue and plates[row.plate] > 1:
            issue = "Один госномер связан с разными карточками телематики"
        if not issue and (not row.service_id or row.service_km is None or row.service_km <= 0):
            issue = f"Нет подтверждённого последнего ТО {SERVICE_LABELS[unit]} с пробегом"
        if not issue and (row.current_km is None or row.current_km < row.service_km):
            issue = "Требуется сверка текущего одометра"
        if not issue and (interval is None or interval <= 0):
            issue = GEARBOX_INTERVAL_ISSUE
        if issue:
            delta = row.confirmed_since_service_km
            if issue == row.issue and delta is not None and row.odometer_at is not None:
                stamp = row.odometer_at.astimezone(MOSCOW)
                issue = f"{issue} По 1С на {stamp:%d.%m.%Y} после ТО {SERVICE_LABELS[unit]}: {delta} км."
            unresolved[row.source] += 1
            review.append((row.source, row.plate, issue))
            continue
        overrun = row.current_km - row.service_km - interval
        if overrun >= (ALERT_OVERRUN_KM if unit == "engine" else 1):
            alerts.append(EngineAlert(row.source, row.vehicle_key, row.plate, row.service_id,
                                      row.service_km, row.current_km, overrun,
                                      "verify" if row.estimated else "invite", unit, interval, row.one_c_date))
    alerts.sort(key=lambda a: (a.action != "invite", -a.overrun_km, a.plate))
    coverage = {source: (totals[source], unresolved[source]) for source in SOURCE_NAMES}
    return EngineDigest(tuple(alerts), coverage, errors, sorted(review))


def _km(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def format_maintenance_message(day: date, alerts: Sequence[EngineAlert], digest: EngineDigest) -> str:
    """Render only the actions reserved for this delivery, not all review cases."""
    by_car: dict[str, list[EngineAlert]] = defaultdict(list)
    for alert in alerts:
        by_car[alert.vehicle_key].append(alert)

    invitations, questions = [], []
    for actions in by_car.values():
        actions.sort(key=lambda a: a.unit)
        plate = actions[0].plate
        confirmed = [a for a in actions if a.action == "invite"]
        estimated = " и ".join(SERVICE_LABELS[a.unit] for a in actions if a.action == "verify")
        # A mixed car is listed once. Never describe its other unit as due on GPS alone.
        if confirmed:
            details = "; ".join(
                f"{SERVICE_LABELS[a.unit]}, {'перепробег ' if index == 0 else ''}{_km(a.overrun_km)} км"
                for index, a in enumerate(confirmed)
            )
            if estimated:
                details += f". {estimated} — только уточнить одометр у водителя."
            invitations.append((-max(a.overrun_km for a in confirmed), f"{plate} — {details}"))
        else:
            question = f"{plate} — запросить текущий пробег. По GPS возможен перепробег {estimated}."
            questions.append((-max(a.overrun_km for a in actions), question))

    def section(title: str, rows: list[tuple[int, str]]) -> str:
        return title + "\n" + ("\n".join(line for _, line in sorted(rows)) or "Нет")

    blocks = [
        f"ТО · {day.day} {_MONTHS[day.month - 1]}",
        section("Пригласить на ТО", invitations),
        section("Уточнить у водителя показания одометра", questions),
    ]
    if digest.errors:
        missing = "; ".join(f"{SOURCE_NAMES[key]} — {reason}" for key, reason in digest.errors.items())
        blocks.append(f"Неполные данные: {missing}.")
    return "\n\n".join(blocks)


def format_alert(alert: EngineAlert) -> str:
    source = SOURCE_NAMES[alert.source]
    due = _km(alert.service_km + alert.interval_km)
    unit = SERVICE_LABELS[alert.unit]
    if alert.action == "verify":
        service = "ТО" if alert.unit == "engine" else f"ТО {unit}"
        return (f"{alert.plate} · {source} — сверить одометр. По GPS около {_km(alert.current_km)} км, "
                f"{service} на {due} км, расчётный перепробег {_km(alert.overrun_km)} км.")
    evidence = f"По 1С на {date.fromisoformat(alert.one_c_date):%d.%m.%Y}" if alert.one_c_date else "Одометр"
    return (f"{alert.plate} · {source} — пригласить на ТО {unit}. {evidence} {_km(alert.current_km)} км, "
            f"ТО на {due} км, перепробег {_km(alert.overrun_km)} км.")


def format_coverage(digest: EngineDigest) -> str:
    lines = []
    for source, name in SOURCE_NAMES.items():
        if source in digest.errors:
            lines.append(f"{name} — {digest.errors[source]}")
        elif source == "drivematics" and digest.drivematics is not None:
            data = digest.drivematics
            time = data.exported_at.astimezone(MOSCOW)
            if data.expected is None:
                count = f"получено {data.received} VIN, полнота неизвестна"
            else:
                count = f"получено {data.matched} из {data.expected} ожидаемых VIN"
                if data.missing:
                    count += f", частичная выгрузка, отсутствуют {data.missing}"
                if data.outside_roster:
                    count += f", вне подтверждённого состава {data.outside_roster}"
            review = digest.coverage[source][1]
            lines.append(f"{name} — выгрузка {time:%d.%m %H:%M} МСК, {count}, требуют сверки {review}.")
        else:
            total, review = digest.coverage[source]
            lines.append(f"{name} — записей в реестре {total}, требуют сверки {review}.")
    return "\n".join(lines)
