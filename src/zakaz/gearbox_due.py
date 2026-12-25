"""Calculate gearbox service due dates using the saved 1C and telematics data."""

import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from zakaz.active_fleet import load_active_fleet
from zakaz.engine_due import GearboxIntervals
from zakaz.engine_due_daily import (
    CHECK_INTERVAL_SECONDS,
    _next_run,
    collect_digest,
    readonly_sessions,
    show_preview,
)
from zakaz.oil_store import card_code, gearbox_key, model_key
from zakaz.storage import OilStandardRow, OilVehicleRow, ServiceMeta
from zakaz.telematics_schedule import DIGEST_TIME, MOSCOW, moscow_slot

logger = logging.getLogger(__name__)
MONITOR_KEY = "gearbox_due_latest"


async def load_gearbox_intervals(sessions) -> GearboxIntervals:
    """Use a unique full plate and a matching 1C configuration before assigning a norm."""
    async with sessions() as session:
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(text("BEGIN"))
        standards = {
            (model, gearbox): interval
            for model, gearbox, interval in await session.execute(
                select(OilStandardRow.model_key, OilStandardRow.gearbox, OilStandardRow.gearbox_interval_km)
                .where(OilStandardRow.gearbox_interval_km > 0)
            )
        }
        if not standards:
            return {}
        fleet_by_plate = (await load_active_fleet(session)).cards
        configurations = defaultdict(list)
        for card in await session.scalars(select(OilVehicleRow).where(OilVehicleRow.plate.is_not(None))):
            configurations[card.plate, card_code(card.code)].append(card)

    intervals = {}
    for plate, cards in fleet_by_plate.items():
        if len(cards) != 1:
            continue
        fleet, = cards
        key = plate, card_code(fleet.code)
        matches = configurations[key]
        if not key[1] or len(matches) != 1:
            continue
        configuration, = matches
        model = model_key(fleet.model)
        gearbox = gearbox_key(configuration.gearbox)
        certificate = fleet.certificate
        configured_certificate = configuration.registration_certificate.strip()
        if not model or model != model_key(configuration.model) or not gearbox:
            continue
        if certificate and configured_certificate and certificate != configured_certificate:
            continue
        if interval := standards.get((model, gearbox)):
            intervals[key] = interval
    return intervals


async def collect_gearbox_digest(sessions, now: datetime, reports_db: Path | None = None, *,
                                 deadline: datetime | None = None):
    intervals = await load_gearbox_intervals(sessions)
    return await collect_digest(sessions, now, reports_db, morning_only=deadline is not None, deadline=deadline,
                                gearbox_intervals=intervals)


def gearbox_due_preview(
    database: Annotated[Path, typer.Option("--database", exists=True, dir_okay=False,
                        help="База заказов 1С и суточных данных СТЕЛС")],
    drivematics_database: Annotated[Path | None, typer.Option("--drivematics-database", exists=True, dir_okay=False,
                       help="Отдельная база снимков Драйвматики")] = None,
    review: Annotated[bool, typer.Option("--review", help="Показать причины по каждой машине для сверки")] = False,
) -> None:
    """Рассчитать ТО КПП по сохранённой телематике и истории 1С."""
    async def preview():
        async with readonly_sessions(database) as sessions:
            return await collect_gearbox_digest(sessions, datetime.now(UTC), drivematics_database)

    try:
        digest = asyncio.run(preview())
    except SQLAlchemyError as exc:
        typer.echo("Не удалось прочитать справочник интервалов ТО КПП.", err=True)
        raise typer.Exit(1) from exc
    typer.echo("Расчёт ТО КПП")
    show_preview(digest, review)


def _monitor_time(settings):
    return settings.engine_due_time_msk if settings.engine_due_chat_id is not None else DIGEST_TIME


async def check_gearbox_monitor(sessions, settings, now: datetime, *, clock=None) -> str:
    scheduled_at = moscow_slot(now, _monitor_time(settings))
    day = scheduled_at.date()
    if now < scheduled_at or (settings.telematics_start_date and day < settings.telematics_start_date):
        return "wait"
    async with sessions() as session:
        row = await session.get(ServiceMeta, MONITOR_KEY)
        previous = row.value if row else None
    previous_result = json.loads(previous) if previous else {}
    digest = await collect_gearbox_digest(sessions, now, settings.drivematics_database, deadline=scheduled_at)
    calculated_at = now if clock is None else clock()
    if calculated_at.astimezone(MOSCOW).date() != day:
        return "rollover"
    result = {
        "day": day.isoformat(),
        "coverage": {source: list(counts) for source, counts in digest.coverage.items()},
        "errors": digest.errors,
        "overdue": [asdict(alert) | {"due_km": alert.service_km + alert.interval_km} for alert in digest.alerts],
    }
    status = "partial" if digest.errors else "recorded"
    if result == {key: value for key, value in previous_result.items() if key != "calculated_at"}:
        return status
    result["calculated_at"] = calculated_at.astimezone(UTC).isoformat()
    payload = json.dumps(result, ensure_ascii=False)
    async with sessions.begin() as session:
        if previous is None:
            insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
            statement = insert(ServiceMeta).values(key=MONITOR_KEY, value=payload).on_conflict_do_nothing()
        else:
            statement = update(ServiceMeta).where(ServiceMeta.key == MONITOR_KEY, ServiceMeta.value == previous)
            statement = statement.values(value=payload)
        await session.execute(statement)
    logger.info("Gearbox service monitoring %s, overdue=%d, coverage=%s", status, len(digest.alerts), digest.coverage)
    return status


async def gearbox_monitor_loop(sessions, settings) -> None:
    while True:
        now = datetime.now(UTC)
        try:
            status = await check_gearbox_monitor(sessions, settings, now, clock=lambda: datetime.now(UTC))
        except Exception as exc:
            logger.warning("Gearbox service monitoring failed (%s)", type(exc).__name__)
            status = "retry"
        delay = CHECK_INTERVAL_SECONDS
        if status in {"wait", "done", "recorded"}:
            delay = min(delay, max(1, (_next_run(now, _monitor_time(settings)) - datetime.now(UTC)).total_seconds()))
        await asyncio.sleep(delay)
