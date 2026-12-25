"""Local-only review and explicit operations on one STELS history. No Telegram delivery."""
from __future__ import annotations

import asyncio
import json
import math
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.engine_due import SourceUnavailable
from zakaz.engine_due_daily import readonly_sessions
from zakaz.engine_due_stels import _check_tick, _registry
from zakaz.fleet_store import HistoryStore
from zakaz.maintenance_monitor import stels_client
from zakaz.maintenance_source import load_mileage_readings
from zakaz.mileage_day import day_bounds
from zakaz.mileage_fleet import ROSTER_MAX_AGE
from zakaz.mileage_ledger import MileageLedger
from zakaz.one_c_search import validated_plate
from zakaz.service_progress import service_summary
from zakaz.stels import StelsError
from zakaz.stels_archive import backfill
from zakaz.stels_assignment import Assignment, record_assignment, revoke_assignment
from zakaz.stels_recovery import load_recovery, measured_path
from zakaz.telematics_schedule import MOSCOW


async def review(sessions, now: datetime, *, plate: str | None = None) -> list[dict]:
    """Explain every car independently of whether it has a service cycle or alert."""
    store = HistoryStore(sessions)
    register = await store.register_time(require_complete=True)
    if register is None or register.utcoffset() is None or not now - ROSTER_MAX_AGE <= register <= now:
        raise ValueError("Для расчёта нужен свежий полный журнал 1С")
    day = now.astimezone(MOSCOW).date() - timedelta(days=1)
    cutoff = day_bounds(day)[1]
    registry, completed, evidence, marker = await _registry(sessions, now, day)
    selected = [(v, start, r) for v, start, r in registry if v is not None and (not plate or r.plate == plate)]
    if plate and not selected:
        raise ValueError("Машина не найдена в списке СТЕЛС")
    codes = {r.plate: r.vehicle_key.removeprefix("1c:") for _, _, r in selected if not r.issue or r.one_c_only}
    histories = await load_mileage_readings(sessions, now=now, vehicle_codes=codes)
    recovery = await load_recovery(sessions, now, plate=plate)
    ledger = MileageLedger(sessions)
    rows = []
    for vehicle, current, reading in selected:
        key = reading.plate
        row = dict(plate=key, odometer_km=None, document_at=None, day_only=None, gps_from=None, through=cutoff,
                   gps_km=None, estimate_km=None, gaps=(), services={}, next="confirm_binding", reason=reading.issue)
        rows.append(row)
        if reading.issue and not reading.one_c_only:
            continue
        history = histories.get(key)
        if history and history.review:
            row.update(next="check_1c", reason=history.review[0])
            continue
        if not history or not history.readings:
            row.update(next="fresh_odometer", reason="Нет достоверного одометра 1С")
            continue
        base = history.readings[-1]
        strict = reading.requires_vehicle_evidence or reading.one_c_only
        if strict and not base.vehicle_verified:
            row.update(next="check_1c", reason="Не подтверждена принадлежность последнего замера")
            continue
        row.update(odometer_km=base.mileage, document_at=base.measured_at, day_only=base.day_only,
                   gps_from=base.gps_from, services=service_summary(history, require_identity=strict))
        if reading.issue or current is None:
            row["reason"] = reading.issue or "Не подтверждена принадлежность GPS"
            continue
        if base.gps_from >= cutoff:
            row.update(next="wait_for_day", reason="Нет завершённых суток после показания")
            continue
        if vehicle.through != day:
            row.update(next="repeat_collection", reason="Сбор за последние завершённые сутки не выполнен")
            continue
        restored = recovery.get(key)
        span = await measured_path(ledger, key, vehicle.uid, base.gps_from, cutoff, current,
                                   recovery=restored, horizon=cutoff)
        row.update(gps_km=span.km if span.segments else None, gaps=span.gaps)
        if vehicle.status == "stels_error":
            row.update(next="repeat_collection", reason="Ошибка получения трека")
        elif span.gaps or not span.segments:
            cursor = base.gps_from
            for window in restored.prior(current) if restored else ():
                if window.start <= cursor:
                    cursor = max(cursor, window.end)
            if cursor < min(current, cutoff):
                row.update(next="confirm_installation", reason="Нужна история установки или новый замер")
            else:
                row.update(next="check_archive", reason="Нужны пропущенные участки GPS или новый замер")
        else:
            estimate = base.mileage + math.floor(span.km)
            row.update(next="estimate_only", estimate_km=estimate,
                       services=service_summary(history, require_identity=strict, estimate_km=estimate))
    await _check_tick(sessions, completed, evidence, marker is not None)
    if (await store.register_time(require_complete=True) != register
            or recovery != await load_recovery(sessions, now, plate=plate)):
        raise ValueError("Журнал или подтверждения СТЕЛС изменились, повторите расчёт")
    return rows


@asynccontextmanager
async def _writer(database: Path):
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=database.resolve().as_uri(),
                                             query={"mode": "rw", "uri": "true"}))
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def _run(coro):
    try:
        return asyncio.run(coro)
    except (ValueError, StelsError, SourceUnavailable) as exc:
        typer.echo(str(exc), err=True)
    except SQLAlchemyError as exc:
        typer.echo(f"Ошибка базы пробега: {type(exc).__name__}", err=True)
    raise typer.Exit(1)


def _plate(value: str) -> str:
    plate = validated_plate(value)
    if not plate:
        raise typer.BadParameter("Укажите полный госномер с регионом")
    return plate


_Database = Annotated[Path, typer.Option("--database", exists=True, dir_okay=False)]


def mileage_review(database: _Database, plate: Annotated[str | None, typer.Option("--plate")] = None):
    """Проверить парк или одну машину без записи. По одной строке JSON на машину, время с поясом."""
    async def run():
        async with readonly_sessions(database) as sessions:
            return await review(sessions, datetime.now(UTC), plate=_plate(plate) if plate else None)

    for row in _run(run()):
        typer.echo(json.dumps(row, ensure_ascii=False, default=datetime.isoformat))


def mileage_accept_history(
    database: _Database,
    through: Annotated[str, typer.Option("--through", help="Точная метка завершённого реестра СТЕЛС, ISO с поясом.")],
):
    """Один раз принять накопленную историю без переносов до явно заданного среза реестра."""
    from zakaz.stels_baseline import accept_history

    async def run():
        try:
            cutoff = datetime.fromisoformat(through)
            if cutoff.utcoffset() is None:
                raise ValueError
        except ValueError:
            raise ValueError("Укажите дату и время завершённого реестра СТЕЛС с часовым поясом") from None
        async with _writer(database) as sessions:
            return await accept_history(sessions, through=cutoff.astimezone(UTC), now=datetime.now(UTC))

    result = _run(run())
    typer.echo(json.dumps(result, ensure_ascii=False))
    if not result["accepted"] and not result["already_applied"]:
        raise typer.Exit(1)


def mileage_attest(
    database: _Database, plate: str, uid: str,
    card: Annotated[str, typer.Option("--card")], vin: Annotated[str, typer.Option("--vin")],
    start: Annotated[str, typer.Option("--from")], end: Annotated[str, typer.Option("--to")],
    source: Annotated[str, typer.Option("--source")],
    revoke: Annotated[bool, typer.Option("--revoke")] = False,
):
    """Учесть или отозвать интервал из акта установки/истории назначений. Даты ISO с часовым поясом."""
    async def run():
        try:
            left, right = datetime.fromisoformat(start), datetime.fromisoformat(end)
        except ValueError:
            raise ValueError("Нужны две даты ISO с точным временем и часовым поясом") from None
        proof = Assignment(_plate(plate), uid, card, vin, left, right, source)
        operation = revoke_assignment if revoke else record_assignment
        async with _writer(database) as sessions:
            return await operation(sessions, proof, now=datetime.now(UTC))

    changed = _run(run())
    typer.echo(("Подтверждение отозвано." if revoke else "Подтверждение сохранено.") if changed else "Без изменений.")


def mileage_backfill(database: _Database, plate: str,
                     days: Annotated[int, typer.Option("--days", min=1, max=31)] = 4):
    """Дозагрузить из СТЕЛС только подтверждённые участки истории одной машины."""
    async def run():
        async with _writer(database) as sessions, stels_client(Settings()) as client:
            return await backfill(sessions, client, _plate(plate), now=datetime.now(UTC), budget=days)

    typer.echo(f"Сохранено версий трека: {_run(run())}.")
