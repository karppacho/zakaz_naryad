"""Reconcile both maintenance actions against saved evidence. No delivery or writes."""

import asyncio
import math
import sqlite3
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from zakaz.active_fleet import load_active_fleet
from zakaz.drivematics_roster import ExportCoverage, archive_directory, report_receipts
from zakaz.engine_due import ALERT_OVERRUN_KM, ENGINE_INTERVAL_KM, EngineAlert, SourceUnavailable
from zakaz.engine_due_daily import collect_maintenance_digest, readonly_sessions
from zakaz.engine_due_drivematics import _report
from zakaz.fleet_store import HistoryStore
from zakaz.gearbox_due import load_gearbox_intervals
from zakaz.maintenance_source import ReadingHistory, load_mileage_readings
from zakaz.mileage_recovery_commands import review
from zakaz.service_progress import service_cycle
from zakaz.storage import OilStandardRow
from zakaz.telematics_schedule import DIGEST_TIME, DRIVEMATICS_TIME, MOSCOW, moscow_slot
from zakaz.verified_backup import verified_backup


@dataclass(frozen=True)
class MaintenanceAudit:
    checked_at: datetime
    register_at: datetime
    coverage: ExportCoverage
    missing_times: int
    standards: int
    missing_intervals: tuple[str, ...]
    invite_cars: int
    verify_cars: int
    invite_units: dict[str, int]
    register_sources: dict[str, int]
    reasons: dict[str, int]


@contextmanager
def _stable_files(paths):
    """Observe commits without holding read transactions across the calculation."""
    with ExitStack() as stack:
        checks = []
        for path in paths:
            if not path.is_file():
                raise ValueError("Нужны копии журнала 1С, Драйвматики и её квитанций.")
            db = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)))
            checks.append((path, path.stat(), db, db.execute("PRAGMA data_version").fetchone()))
        yield
        for path, before, db, version in checks:
            if (not path.is_file() or path.stat().st_ino != before.st_ino
                    or path.stat().st_mtime_ns != before.st_mtime_ns
                    or db.execute("PRAGMA data_version").fetchone() != version):
                raise ValueError("Исходные данные изменились во время сверки. Повторите на едином срезе.")


def _reason(alert: EngineAlert, history: ReadingHistory | None, intervals, gps, sample, end: datetime) -> str:
    """Check a decision, not a second candidate selection or a reconstruction of missing data."""
    if history is None:
        return "cycle"
    cycle = service_cycle(history, alert.unit, require_identity=True)
    if (isinstance(cycle, str) or cycle.service.event_id != alert.service_id
            or cycle.service.mileage != alert.service_km):
        return "cycle"
    engine = alert.unit == "engine"
    interval = ENGINE_INTERVAL_KM if engine else intervals.get((alert.plate, alert.vehicle_key.removeprefix("1c:")))
    minimum = ALERT_OVERRUN_KM if engine else 1
    if (not interval or alert.interval_km != interval or alert.overrun_km < minimum
            or alert.current_km - alert.service_km - interval != alert.overrun_km):
        return "interval"

    last = cycle.odometer
    if alert.action == "invite":
        if alert.one_c_date is not None:
            if (alert.current_km != last.mileage
                    or alert.one_c_date != last.measured_at.astimezone(MOSCOW).date().isoformat()):
                return "measurement"
            return "register"
        if (alert.source == "drivematics" and sample is not None and sample.measured_at is not None
                and sample.mileage_km == alert.current_km):
            return "panel"
        return "measurement"

    if (alert.source != "stels" or alert.one_c_date or cycle.confirmed_km >= interval + minimum
            or not gps or gps["odometer_km"] != last.mileage or gps["document_at"] != last.measured_at
            or gps["day_only"] != last.day_only or gps["gps_from"] != last.gps_from
            or gps["through"] != end or not last.gps_from < end
            or gps["gps_km"] is None or not math.isfinite(gps["gps_km"])
            or last.mileage + math.floor(gps["gps_km"]) != alert.current_km):
        return "path"
    if gps["gaps"] and gps["next"] == "check_archive" and gps["estimate_km"] is None:
        return "gps_partial"
    if not gps["gaps"] and gps["next"] == "estimate_only" and gps["estimate_km"] == alert.current_km:
        return "gps"
    return "path"


def _summarize(items, *, checked_at, register_at, coverage, missing_times, standards, missing_intervals):
    invited = {a.vehicle_key for a, _ in items if a.action == "invite"}
    questions = {a.vehicle_key for a, _ in items if a.action == "verify"}
    return MaintenanceAudit(
        checked_at, register_at, coverage, missing_times, standards, missing_intervals,
        len(invited), len(questions - invited),
        dict(Counter(a.unit for a, _ in items if a.action == "invite")),
        dict(Counter(a.source for a, reason in items if reason == "register")),
        dict(Counter(reason for _, reason in items)),
    )


async def load_maintenance_audit(database: Path, reports_database: Path, *, now: datetime) -> MaintenanceAudit:
    """Audit the daily morning export and latest completed STELS day on isolated copies."""
    start = moscow_slot(now, DRIVEMATICS_TIME)
    cutoff = min(now, moscow_slot(now, DIGEST_TIME))
    end = start.replace(hour=0, minute=0)
    paths = (database, reports_database, archive_directory(reports_database) / "schedule.sqlite3")
    with _stable_files(paths):
        if not report_receipts(reports_database, cutoff, start=start):
            raise ValueError("Нет подтверждения утренней выгрузки Драйвматики.")
        async with readonly_sessions(database) as sessions, readonly_sessions(reports_database) as reports:
            digest = await collect_maintenance_digest(
                sessions, now, reports_database, include_gearbox=True, morning_only=True, deadline=cutoff,
            )
            if digest.errors or digest.register_at is None or digest.drivematics is None:
                raise ValueError("Нужны свежий полный журнал 1С, оба источника пробега и расчёт обоих узлов.")
            try:
                snapshot = await _report(reports, now, start, cutoff, reports_database)
                routes = await review(sessions, now) if any(a.action == "verify" for a in digest.alerts) else []
            except SourceUnavailable:
                raise ValueError("Не удалось повторно подтвердить источник пробега.") from None
            coverage = snapshot.coverage
            if (coverage != digest.drivematics or not coverage.expected
                    or coverage.missing or coverage.outside_roster):
                raise ValueError("Состав утреннего отчёта Драйвматики не подтверждён полностью.")
            samples = {row.vin: row for row in snapshot.rows}
            paths_by_plate = {row["plate"]: row for row in routes}
            codes = {a.plate: a.vehicle_key.removeprefix("1c:") for a in digest.alerts}
            histories = await load_mileage_readings(sessions, vehicle_codes=codes, now=now)
            intervals = await load_gearbox_intervals(sessions)
            async with sessions() as session:
                fleet = await load_active_fleet(session)
                standards = list(await session.scalars(select(OilStandardRow)))
            missing = tuple(sorted(
                f"{row.make} {row.model} · {row.gearbox}" for row in standards if not row.gearbox_interval_km
            ))
            items = []
            for alert in digest.alerts:
                card = fleet.unique(alert.plate)
                sample = samples.get(card.vin) if card else None
                reason = _reason(alert, histories.get(alert.plate), intervals,
                                 paths_by_plate.get(alert.plate), sample, end)
                items.append((alert, reason))
            if await HistoryStore(sessions).register_time(require_complete=True) != digest.register_at:
                raise ValueError("Журнал 1С изменился во время сверки.")
            return _summarize(
                items, checked_at=now, register_at=digest.register_at, coverage=coverage,
                missing_times=sum(row.measured_at is None for row in snapshot.rows),
                standards=len(standards), missing_intervals=missing,
            )


def audit_backup(directory: Path) -> MaintenanceAudit:
    """Recreate the normal reports layout in a private temporary directory."""
    with verified_backup(directory, include_mileage=True) as workspace:
        return asyncio.run(load_maintenance_audit(
            workspace / "zakaz.db", workspace / "zakaz-pilot.db", now=datetime.now(UTC),
        ))


def format_maintenance_audit(audit: MaintenanceAudit) -> str:
    """Aggregate only: no vehicle identifiers, order IDs, personal data or sendable message."""
    def stamp(value):
        return value.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M:%S")

    reasons = Counter(audit.reasons)
    missing = ", ".join(audit.missing_intervals) or ("нет" if audit.standards else "справочник пуст")
    cutoff = audit.checked_at.astimezone(MOSCOW).strftime("%d.%m.%Y")
    return "\n".join((
        f"Сверка ТО на {stamp(audit.checked_at)} МСК. Журнал 1С: {stamp(audit.register_at)} МСК.",
        f"Расчёт до учёта отправок: пригласить {audit.invite_cars} машин "
        f"(ДВС: {audit.invite_units.get('engine', 0)}, КПП: {audit.invite_units.get('gearbox', 0)}); "
        f"только уточнить одометр: {audit.verify_cars}.",
        f"Основания приглашений: по последнему показанию 1С — {reasons['register']} "
        f"(СТЕЛС: {audit.register_sources.get('stels', 0)}, Драйвматика: "
        f"{audit.register_sources.get('drivematics', 0)}), по одометру со временем замера — {reasons['panel']}.",
        f"Только проверка одометра: полный путь GPS — {reasons['gps']}, "
        f"известные участки с пробелами — {reasons['gps_partial']}.",
        f"GPS — после последнего замера 1С (если известна только дата — со следующих суток) до {cutoff} 00:00 МСК.",
        f"Не подтверждены среди этих оснований: цикл ТО — {reasons['cycle']}, интервал или порог — {reasons['interval']}, "
        f"показание — {reasons['measurement']}, путь — {reasons['path']}.",
        f"Драйвматика: выгрузка {stamp(audit.coverage.exported_at)} МСК; "
        f"без времени замера в базе — {audit.missing_times} из {audit.coverage.received}.",
        f"КПП: интервалы заполнены для {audit.standards - len(audit.missing_intervals)} из {audit.standards} "
        f"комплектаций. Без интервала: {missing}.",
    ))
