"""Read both fleets and run the daily opt-in service notification."""

import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.drivematics_roster import ExportCoverage
from zakaz.engine_due import (
    REGISTER_MAX_AGE,
    SOURCE_NAMES,
    EngineDigest,
    EngineReading,
    GearboxIntervals,
    SourceUnavailable,
    evaluate,
    format_alert,
    format_coverage,
)
from zakaz.fleet_store import HistoryStore
from zakaz.telematics_schedule import DRIVEMATICS_TIME, MOSCOW, moscow_slot

logger = logging.getLogger(__name__)
CHECK_INTERVAL_SECONDS = 300


@asynccontextmanager
async def readonly_sessions(database: Path):
    url = URL.create("sqlite+aiosqlite", database=database.resolve().as_uri(),
                     query={"mode": "ro", "uri": "true"})
    engine = create_async_engine(url, connect_args={"timeout": 30})
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def collect_digest(
    sessions, now: datetime, reports_db: Path | None = None, *, morning_only: bool = False, deadline: datetime | None = None,
    gearbox_intervals: GearboxIntervals | None = None,
) -> EngineDigest:
    store = HistoryStore(sessions)
    register = await _fresh_register(store, now)
    if register is None:
        return _unavailable_digest("нет свежего полного журнала 1С")
    readings, errors, drivematics = await _collect_readings(
        sessions, now, reports_db, morning_only=morning_only, deadline=deadline, gearbox_intervals=gearbox_intervals,
    )
    if await store.register_time(require_complete=True) != register:
        return _unavailable_digest("журнал 1С изменился во время расчёта")
    unit = "engine" if gearbox_intervals is None else "gearbox"
    digest = evaluate(readings, errors, unit=unit)
    digest.drivematics = drivematics
    digest.register_at = register
    return digest


async def _fresh_register(store: HistoryStore, now: datetime) -> datetime | None:
    if now.utcoffset() is None:
        raise ValueError("Для расчёта ТО нужно время с часовым поясом")
    # A missing night can hide newer maintenance even when both telemetry
    # sources are fresh. Leave the day open for a retry, not an empty receipt.
    register = await store.register_time(require_complete=True)
    if (register is None or register.utcoffset() is None
            or not now - REGISTER_MAX_AGE <= register <= now):
        return None
    return register


def _unavailable_digest(reason: str) -> EngineDigest:
    return evaluate([], dict.fromkeys(SOURCE_NAMES, reason))


async def _collect_readings(
    sessions, now: datetime, reports_db: Path | None, *, morning_only: bool, deadline: datetime | None,
    gearbox_intervals: GearboxIntervals | None = None,
) -> tuple[list[EngineReading], dict[str, str], ExportCoverage | None]:
    interval_arg = {} if gearbox_intervals is None else {"gearbox_intervals": gearbox_intervals}

    async def drive():
        from zakaz.engine_due_drivematics import collect_drivematics_with_coverage

        not_before = moscow_slot(now, DRIVEMATICS_TIME) if morning_only else None
        if reports_db is None:
            return await collect_drivematics_with_coverage(
                sessions, now, not_before=not_before, deadline=deadline, **interval_arg,
            )
        async with readonly_sessions(reports_db) as reports:
            return await collect_drivematics_with_coverage(
                sessions, now, report_sessions=reports, not_before=not_before, deadline=deadline, database=reports_db,
                **interval_arg,
            )

    async def stels():
        from zakaz.engine_due_stels import collect_stels

        return await collect_stels(sessions, now, **interval_arg)

    readings = []
    errors = {}
    drivematics = None
    for source, fetch in (("drivematics", drive), ("stels", stels)):
        try:
            result = await fetch()
            if source == "drivematics":
                result, drivematics = result
            readings.extend(result)
        except SourceUnavailable as exc:
            errors[source] = str(exc)
        except Exception as exc:
            logger.warning("Maintenance data unavailable (%s, %s)", source, type(exc).__name__)
            errors[source] = "не удалось прочитать данные источника"
    return readings, errors, drivematics


def _identity_conflicts(readings: list[EngineReading]) -> set[tuple[str, str]]:
    vehicle_keys_by_plate = defaultdict(set)
    plates_by_vehicle_key = defaultdict(set)
    sources_by_identity = defaultdict(set)
    for row in readings:
        if row.plate:
            vehicle_keys_by_plate[row.plate].add(row.vehicle_key)
            plates_by_vehicle_key[row.vehicle_key].add(row.plate)
        sources_by_identity[row.vehicle_key, row.plate].add(row.source)
    return {
        (vehicle_key, plate)
        for (vehicle_key, plate), sources in sources_by_identity.items()
        if len(vehicle_keys_by_plate[plate]) > 1 or len(plates_by_vehicle_key[vehicle_key]) > 1 or len(sources) > 1
    }


def _combine_units(
    engine_rows: list[EngineReading], gearbox_rows: list[EngineReading],
    engine_errors: dict[str, str], gearbox_errors: dict[str, str],
    drivematics: ExportCoverage | None,
) -> EngineDigest:
    readings = engine_rows + gearbox_rows
    conflicts = _identity_conflicts(readings)

    def checked(row: EngineReading) -> EngineReading:
        if not row.issue and (row.vehicle_key, row.plate) in conflicts:
            return replace(row, issue="Неоднозначная связь госномера с карточкой или источником телематики")
        return row

    engine = evaluate([checked(row) for row in engine_rows], engine_errors)
    gearbox = evaluate([checked(row) for row in gearbox_rows], gearbox_errors, unit="gearbox")
    review = sorted(
        (source, plate, f"{label}: {issue}")
        for label, digest in (("ДВС", engine), ("КПП", gearbox))
        for source, plate, issue in digest.review
    )
    unresolved = {(source, plate) for source, plate, _ in review}
    identities_by_source = defaultdict(set)
    for row in readings:
        identities_by_source[row.source].add((row.vehicle_key, row.plate))

    coverage = {}
    errors = {}
    for source in SOURCE_NAMES:
        identities = identities_by_source[source]
        coverage[source] = (len(identities), sum((source, plate) in unresolved for _, plate in identities))
        engine_error = engine_errors.get(source)
        gearbox_error = gearbox_errors.get(source)
        if engine_error and engine_error == gearbox_error:
            errors[source] = engine_error
        elif engine_error or gearbox_error:
            errors[source] = "; ".join(
                f"{label}: {error}"
                for label, error in (("ДВС", engine_error), ("КПП", gearbox_error))
                if error
            )
    return EngineDigest(engine.alerts + gearbox.alerts, coverage, errors, review, drivematics)


async def collect_maintenance_digest(
    sessions, now: datetime, reports_db: Path | None = None, *, include_gearbox: bool = False,
    morning_only: bool = False, deadline: datetime | None = None,
) -> EngineDigest:
    """Collect enabled service units against one complete 1C register version."""
    if not include_gearbox:
        return await collect_digest(sessions, now, reports_db, morning_only=morning_only, deadline=deadline)

    from zakaz.gearbox_due import load_gearbox_intervals

    store = HistoryStore(sessions)
    register = await _fresh_register(store, now)
    if register is None:
        return _unavailable_digest("нет свежего полного журнала 1С")
    engine_rows, engine_errors, engine_export = await _collect_readings(
        sessions, now, reports_db, morning_only=morning_only, deadline=deadline,
    )
    if await store.register_time(require_complete=True) != register:
        return _unavailable_digest("журнал 1С изменился во время расчёта")
    try:
        gearbox_intervals = await load_gearbox_intervals(sessions)
    except Exception as exc:
        logger.warning("Gearbox service intervals unavailable (%s)", type(exc).__name__)
        gearbox_rows, gearbox_errors, gearbox_export = [], dict.fromkeys(
            SOURCE_NAMES, "не удалось прочитать интервалы ТО",
        ), None
    else:
        gearbox_rows, gearbox_errors, gearbox_export = await _collect_readings(
            sessions, now, reports_db, morning_only=morning_only, deadline=deadline,
            gearbox_intervals=gearbox_intervals,
        )
    if await store.register_time(require_complete=True) != register:
        return _unavailable_digest("журнал 1С изменился во время расчёта")
    digest = _combine_units(engine_rows, gearbox_rows, engine_errors, gearbox_errors, engine_export or gearbox_export)
    digest.register_at = register
    return digest


def engine_due_preview(
    database: Annotated[Path, typer.Option("--database", exists=True, dir_okay=False,
                        help="База заказов 1С и суточных данных СТЕЛС")],
    drivematics_database: Annotated[Path | None, typer.Option("--drivematics-database",
                       exists=True, dir_okay=False, help="Отдельная база снимков Драйвматики")] = None,
    review: Annotated[bool, typer.Option("--review", help="Показать причины по каждой машине для сверки")] = False,
) -> None:
    """Рассчитать ТО ДВС на сохранённых данных без записи в базу и отправки в Telegram."""
    async def preview():
        async with readonly_sessions(database) as sessions:
            return await collect_digest(sessions, datetime.now(UTC), drivematics_database)

    show_preview(asyncio.run(preview()), review)


def show_preview(digest, review: bool) -> None:
    typer.echo(format_coverage(digest))
    for alert in digest.alerts:
        typer.echo(format_alert(alert))
    if not digest.alerts:
        typer.echo("Среди проверенных машин поводов для сообщения нет.")
    if review:
        for source, plate, reason in digest.review:
            typer.echo(f"{SOURCE_NAMES[source]} · {plate} — {reason}")
    if digest.errors:
        raise typer.Exit(1)


def _next_run(now: datetime, at: time) -> datetime:
    today = moscow_slot(now, at)
    return today if now < today else today + timedelta(days=1)


async def check_daily(service, bot, settings, now: datetime, *, clock=None) -> str:
    from zakaz.engine_due_delivery import daily_done, deliver_digest

    chat_id = settings.engine_due_chat_id
    scheduled_at = moscow_slot(now, settings.engine_due_time_msk)
    if chat_id is None or now < scheduled_at:
        return "wait"
    local_date = scheduled_at.date()
    if settings.telematics_start_date is not None and local_date < settings.telematics_start_date:
        return "wait"
    if chat_id < 0 and not settings.engine_due_group_enabled:
        return "inactive"
    if await daily_done(service.sessions, chat_id, now):
        return "done"
    if chat_id > 0 and await service.get_role(chat_id) != "worker":
        return "inactive"
    if settings.engine_due_gearbox_enabled:
        digest = await collect_maintenance_digest(
            service.sessions, now, settings.drivematics_database, include_gearbox=True,
            morning_only=True, deadline=scheduled_at,
        )
    else:
        digest = await collect_digest(
            service.sessions, now, settings.drivematics_database, morning_only=True, deadline=scheduled_at,
        )
    if digest.errors:
        logger.warning("Maintenance sources unavailable: %s", ", ".join(sorted(digest.errors)))
    if len(digest.errors) == len(SOURCE_NAMES) and not digest.alerts:
        return "unavailable"
    if chat_id > 0 and await service.get_role(chat_id) != "worker":
        return "inactive"
    sending_at = clock() if clock else now
    if sending_at.astimezone(MOSCOW).date() != local_date:
        return "rollover"
    if sending_at < scheduled_at:
        return "wait"
    outcome = await deliver_digest(service.sessions, bot, chat_id, digest, sending_at)
    logger.info("Maintenance digest %s, eligible=%d, coverage=%s", outcome, len(digest.alerts), digest.coverage)
    if digest.drivematics is not None:
        logger.info("Maintenance Drivematics coverage: %s", format_coverage(digest).splitlines()[0])
    return outcome


async def engine_due_loop(service, bot, settings) -> None:
    logger.info("Engine service digest scheduler active at %s MSK; first date %s",
                settings.engine_due_time_msk.strftime("%H:%M"), settings.telematics_start_date or "unrestricted")
    while True:
        now = datetime.now(UTC)
        try:
            outcome = await check_daily(service, bot, settings, now, clock=lambda: datetime.now(UTC))
        except Exception as exc:
            logger.warning("Daily engine service check failed (%s)", type(exc).__name__)
            outcome = "retry"
        delay = CHECK_INTERVAL_SECONDS
        if outcome not in {"retry", "pending", "unavailable", "inactive"}:
            next_run = _next_run(now, settings.engine_due_time_msk)
            # Recheck the wall clock periodically in case it changes while the bot sleeps.
            delay = min(delay, max(1, (next_run - datetime.now(UTC)).total_seconds()))
        await asyncio.sleep(delay)
