"""Read-only comparison of STELS track distance with 1C odometer readings."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
from sqlalchemy import URL, make_url, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.active_fleet import load_active_fleet
from zakaz.config import Settings
from zakaz.maintenance_monitor import match_objects, stels_client, verified_object_bindings
from zakaz.maintenance_source import load_mileage_readings
from zakaz.mileage_day import day_bounds
from zakaz.mileage_fleet import (
    GPS_BINDING_ISSUE,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsRosterRun,
    _utc,
    current_gps_start,
    has_stels_binding_evidence,
    has_stels_track_history,
)
from zakaz.mileage_ledger import MileageLedger
from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.service_progress import REGISTER_ISSUE, confirmed_lines, estimated_lines, vehicle_history
from zakaz.stels import StelsError, track_segments
from zakaz.stels_binding_trust import saved_period_trusted
from zakaz.stels_identity_cache import load_stels_identity_metadata
from zakaz.stels_recovery import load_recovery, measured_path

MOSCOW = ZoneInfo("Europe/Moscow")
LIVE_MAX_PERIOD = timedelta(days=2)


def _moment(value: str) -> datetime:
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Укажите дату в формате ГГГГ-ММ-ДД или дату и время ISO") from None
    if date.utcoffset() is None:
        date = date.replace(tzinfo=MOSCOW)
    return date.astimezone(UTC)


@asynccontextmanager
async def readonly_sessions(database: Path | None, configured_url: str):
    url = make_url(configured_url)
    if database is not None or url.get_backend_name() == "sqlite":
        path = (database or Path(url.database or "")).resolve()
        if not path.is_file():
            raise ValueError("База 1С бота не найдена. Укажите существующий файл через --database")
        url = URL.create("sqlite+aiosqlite", database=path.as_uri(),
                         query={"mode": "ro", "uri": "true"})
        engine = create_async_engine(url)
    elif url.drivername == "postgresql+asyncpg":
        engine = create_async_engine(url, connect_args={
            "server_settings": {"default_transaction_read_only": "on"},
        })
    else:
        raise ValueError("Для чтения отметок нужна база SQLite или PostgreSQL бота")
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@dataclass
class MileagePeriod:
    start: datetime
    end: datetime

def _stamp(date):
    return date.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M:%S МСК")


async def mileage_report(client, plate, period):
    if not timedelta(0) < period.end - period.start <= LIVE_MAX_PERIOD:
        raise ValueError("Для диагностики СТЕЛС задайте период не более двух суток")
    objects = await client.list_objects()
    matches = match_objects(objects)
    if plate not in verified_object_bindings(objects, matches):
        raise ValueError(GPS_BINDING_ISSUE)
    uid = matches[plate]
    distance = 0.0
    accepted = connected = 0
    covered = timedelta(0)
    first = last = None
    start = period.start
    while start < period.end:
        end = min(start + timedelta(days=1), period.end)
        points = await client.positions(uid, start, end)
        for point, segment in track_segments(points, last):
            if last is not None and segment is not None:
                distance += segment
                connected += 1
                covered += point.time - last.time
            first = first or point
            last = point
            accepted += 1
        start = end
    lines = [
        f"{plate} · {_stamp(period.start)} — {_stamp(period.end)}",
        "Диагностика текущего трекера по реестру СТЕЛС. Принадлежность исторического трека машине не подтверждена.",
    ]
    if not first:
        lines.append("За период нет пригодных GPS-точек. Расчёт пробега недоступен.")
    else:
        lines.append(f"GPS-точек: {accepted}. Первая: {_stamp(first.time)}. Последняя: {_stamp(last.time)}.")
        if not connected:
            lines.append("Нет двух точек, по которым можно посчитать участок пути.")
        else:
            lines.append(f"Пробег по GPS: {distance:.2f} км.")
            if covered < period.end - period.start:
                lines.append(f"Частичное покрытие: {covered.total_seconds() / 3600:.2f} ч. "
                             f"Разрывов между участками: {accepted - connected - 1}.")
    return "\n".join(lines)


async def _stored_report(sessions, plate, end, compare, now):
    async with sessions() as session:
        active = await load_active_fleet(session, suffix_at=now)
        codes = active.codes(plate)
        if len(codes) != 1 or not card_code(codes[0]):
            raise ValueError("Требуется сверка карточки машины в 1С")
        code = card_code(codes[0])
        vehicle = await session.get(MileageVehicle, plate)
        gps_start = None
        has_versions = await has_stels_track_history(session)
        if has_versions and await has_stels_binding_evidence(session):
            binding = await session.get(StelsBindingEvidence, plate)
            roster = await session.get(StelsRosterRun, 1)
            if vehicle and card_code(vehicle.vehicle_code or "") == code:
                gps_start = current_gps_start(vehicle, binding, roster, now)
                if gps_start is not None:
                    period = await session.get(StelsBindingPeriod, (plate, gps_start))
                    if period and (period.valid_to is not None or period.uid != vehicle.uid
                                   or not await saved_period_trusted(session, period, active, now)):
                        gps_start = None
        identity = (await load_stels_identity_metadata(session, plate, uid=vehicle.uid, vehicle_code=code)
                    if not compare and gps_start is not None else None)
        strict = gps_start is None or bool(identity and not identity.paused_at and identity.source == "stels_vin_suffix")
    if compare:
        # A historical comparison of two readings makes no claim about the latest service.
        history = (await load_mileage_readings(sessions, vehicle_codes={plate: code}, now=end)).get(plate)
        current = False
    else:
        history, current = await vehicle_history(sessions, plate, code, now=now, as_of=end)
    if history is None or not history.readings:
        issue = history.review[0] if history and history.review else "Нет достоверного замера одометра 1С"
        raise ValueError(issue)
    latest = history.readings[-1]
    first = latest
    if compare:
        first = next((r for r in reversed(history.readings) if r.gps_from < latest.gps_from), None)
        if first is None:
            raise ValueError("Для сравнения не хватает предыдущего достоверного показания 1С")
    start = first.gps_from
    requested_end = latest.gps_from if compare else end
    lines = [f"{plate} · {_stamp(start)} — {_stamp(requested_end)}",
             f"Начальная отметка 1С: {first.mileage} км, {_stamp(first.measured_at)}"
             + (" (без точного часа)." if first.day_only else ".")]
    if compare:
        reference = latest.mileage - first.mileage
        lines.append(f"Конечная отметка 1С: {latest.mileage} км, {_stamp(latest.measured_at)}"
                     + (" (без точного часа)." if latest.day_only else "."))
        lines.append(f"Пробег между отметками 1С: {reference} км.")
    if history.review:
        return "\n".join([*lines, history.review[0]])
    if not compare:
        if current:
            lines.extend(confirmed_lines(history, require_identity=strict))
        else:
            lines.append(REGISTER_ISSUE)
    historical_end = None
    recovered = None
    if has_versions and gps_start is not None and start < gps_start:
        recovered = (await load_recovery(sessions, now, plate=plate)).get(plate)
        if recovered and not any(w.start < requested_end and start < w.end for w in recovered.prior(gps_start)):
            recovered = None
    if has_versions and not recovered and (gps_start is None or requested_end <= gps_start):
        async with sessions() as session:
            candidates = await session.scalars(select(StelsBindingPeriod).where(
                StelsBindingPeriod.plate == plate,
                StelsBindingPeriod.valid_from < requested_end, StelsBindingPeriod.valid_to >= requested_end,
            ))
            periods = list(candidates)
            trusted = len(periods) == 1 and await saved_period_trusted(session, periods[0], active, now)
        if trusted:
            archived = periods[0]
            uid, gps_start, historical_end = archived.uid, _utc(archived.valid_from), _utc(archived.valid_to)
            lines.append(f"Исторический период связи: {_stamp(gps_start)} — {_stamp(historical_end)}.")
    if gps_start is None:
        return "\n".join([*lines, GPS_BINDING_ISSUE])
    if historical_end is None:
        if vehicle.through is None:
            return "\n".join([*lines, "Нет завершённых GPS-суток по действующей привязке."])
        uid = vehicle.uid
        actual_end = min(requested_end, day_bounds(vehicle.through)[1])
    else:
        actual_end = min(requested_end, historical_end)
    actual_start = start if recovered else max(start, gps_start)
    if actual_end <= actual_start:
        return "\n".join([*lines, "Нет сохранённых GPS-данных за запрошенный период после подтверждения привязки."])
    if (actual_start, actual_end) != (start, requested_end):
        lines.append(f"Сохранённые сутки по подтверждённой привязке: {_stamp(actual_start)} — {_stamp(actual_end)}.")
    ledger = MileageLedger(sessions)
    if recovered:
        span = await measured_path(ledger, plate, uid, start, actual_end, gps_start,
                                   recovery=recovered, horizon=day_bounds(vehicle.through)[1])
        if recovered != (await load_recovery(sessions, now, plate=plate)).get(plate):
            raise ValueError("Изменилось подтверждение истории установки СТЕЛС, повторите расчёт")
    else:
        span = await ledger.distance(
            plate, uid, actual_start, actual_end, binding_since=gps_start, binding_until=historical_end,
        )
    if not span.segments:
        return "\n".join([*lines, "Нет пригодных сохранённых GPS-сегментов."])
    lines.append(f"Путь по доступным GPS-сегментам: {span.km:.2f} км, покрытие {span.covered_seconds / 3600:.2f} ч.")
    lines.append(f"Дней без пути: {span.missing_days}, частичных: {span.partial_days}.")
    complete = ((actual_start, actual_end) == (start, requested_end)
                and not (span.missing_days or span.partial_days)
                and (historical_end is not None or vehicle.status != "stels_error"))
    if complete:
        lines.append(f"Расчётный одометр: {first.mileage + span.km:.2f} км на {_stamp(span.last_at)}.")
        if not compare and current:
            lines.extend(estimated_lines(history, span.km, require_identity=strict))
        if compare and not (first.day_only or latest.day_only):
            lines.append(f"Разница (GPS минус 1С): {span.km - reference:+.2f} км.")
        elif compare:
            lines.append("Для сравнения GPS с одометром нужно точное время обеих отметок 1С.")
    else:
        lines.append("Покрытия недостаточно для оценки одометра или полного сравнения.")
    return "\n".join(lines)


async def _run(plate, start_text, end_text, compare, stels_only, database):
    plate = validated_plate(plate)
    if not plate:
        raise ValueError("Укажите полный госномер автомобиля с регионом")
    now = datetime.now(UTC)
    end = _moment(end_text) if end_text else now
    if end > now:
        raise ValueError("Конец периода не может быть в будущем")
    if stels_only:
        if not start_text or not end_text or compare or database is not None:
            raise ValueError("Для --stels-only укажите --from и --to, без --compare и --database")
        start = _moment(start_text)
        if not timedelta(0) < end - start <= LIVE_MAX_PERIOD:
            raise ValueError("Для диагностики СТЕЛС задайте период не более двух суток")
        async with stels_client(Settings()) as client:
            return await mileage_report(client, plate, MileagePeriod(start, end))
    if start_text:
        raise ValueError("--from используется с --stels-only; для сверки двух отметок есть --compare")
    async with readonly_sessions(database, Settings().database_url) as sessions:
        return await _stored_report(sessions, plate, end, compare, now)


def mileage_check(
    plate: Annotated[str, typer.Argument(help="Полный госномер с регионом.")],
    start: Annotated[str | None, typer.Option("--from", help="Начало периода только для --stels-only.")] = None,
    end: Annotated[str | None, typer.Option("--to", help="Конец периода. Даты без часового пояса — МСК.")] = None,
    compare: Annotated[bool, typer.Option("--compare", help="Сравнить две последние отметки 1С.")] = False,
    stels_only: Annotated[bool, typer.Option("--stels-only", help="Диагностика текущего трекера за период до двух суток.")] = False,
    database: Annotated[Path | None, typer.Option("--database", help="Существующая SQLite-база рабочего бота.")] = None,
):
    """Проверить пробег одной машины. Читает данные без отправки в Telegram."""
    try:
        typer.echo(asyncio.run(_run(plate, start, end, compare, stels_only, database)))
    except (ValueError, StelsError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except SQLAlchemyError:
        typer.echo("Не удалось прочитать отметки 1С. Проверьте базу рабочего бота.", err=True)
        raise typer.Exit(1) from None
