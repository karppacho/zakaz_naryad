"""Local commands for the independent daily mileage worker and its read-only status."""
import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import URL, func, make_url, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.active_fleet import load_active_fleet
from zakaz.config import Settings
from zakaz.maintenance_monitor import stels_client
from zakaz.mileage_check import _moment, readonly_sessions
from zakaz.mileage_daily import (
    MSK,
    MileageDatabaseError,
    _utc,
    confirm_stels_installation,
    run_daily,
)
from zakaz.mileage_day import day_bounds
from zakaz.mileage_fleet import (
    GPS_BINDING_ISSUE,
    MileageComparison,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsRosterRun,
    current_gps_start,
    has_stels_binding_evidence,
    has_stels_track_history,
)
from zakaz.mileage_ledger import MileageDayRow, MileageLedger
from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.service_progress import REGISTER_ISSUE, confirmed_lines, estimated_lines, vehicle_history
from zakaz.stels import StelsError
from zakaz.stels_binding_trust import saved_period_trusted
from zakaz.stels_identity_cache import load_stels_identity_metadata, load_stels_identity_run
from zakaz.stels_recovery import load_recovery, measured_path

_LABEL = {
    "pending": "первичный расчёт", "tracked": "расчёт без пропусков после замера",
    "binding_review": "проверить привязку", "reading_review": "проверить данные 1С",
    "partial": "в GPS есть пропуски", "awaiting_reading": "ожидается показание 1С",
    "stels_error": "сбой чтения STELS", "complete": "полное временное покрытие",
    "track_review": "версии трека расходятся",
    "no_data": "нет GPS-данных",
}
_IDENTITY_BASIS = {
    "stels_full_vin": "госномеру из СТЕЛС и полному VIN из документов 1С",
    "stels_vin_suffix": "госномеру из СТЕЛС и однозначному окончанию VIN из документов 1С",
}


async def _sync(database, days_per_car):
    settings = Settings()
    url = URL.create("sqlite+aiosqlite", database=str(database.resolve())) if database else make_url(settings.database_url)
    if url.get_backend_name() == "sqlite" and not Path(url.database or "").is_file():
        raise ValueError("База бота не найдена")
    engine = create_async_engine(url, connect_args={"timeout": 30} if url.get_backend_name() == "sqlite" else {})
    try:
        async with stels_client(settings) as client:
            return await run_daily(async_sessionmaker(engine, expire_on_commit=False), client, days_per_car=days_per_car)
    finally:
        await engine.dispose()


def mileage_daily(database: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
                  days_per_car: Annotated[int, typer.Option(min=1)] = 4):
    """Обновить дневной пробег и сверки с одометрами в БД бота."""
    try:
        stats = asyncio.run(_sync(database, days_per_car))
    except (ValueError, StelsError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except MileageDatabaseError as exc:
        code = -1 if exc.sqlite_errorcode is None else exc.sqlite_errorcode
        typer.echo(f"ZAKAZ_DB_FAILURE stage={exc.stage} sqlite={exc.sqlite_errorname or 'unknown'} code={code}", err=True)
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except SQLAlchemyError as exc:
        typer.echo("ZAKAZ_DB_FAILURE stage=open_database sqlite=unknown code=-1", err=True)
        typer.echo(f"Ошибка базы при учёте пробега ({type(exc).__name__}). Проверьте соединение и миграции.", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Машин в учёте: {stats['vehicles']}. Проверить привязку: {stats['binding_review']}. "
               f"Обработано машино-суток: {stats['stored']}, ответов без данных: {stats['no_data']}. "
               f"Ошибок запросов: {stats['errors']}.")
    if stats["errors"]:
        raise typer.Exit(1)


def _stamp(value):
    return _utc(value).astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК")


async def _status(database, plate):
    now = datetime.now(UTC)
    yesterday = now.astimezone(MSK).date() - timedelta(days=1)
    async with readonly_sessions(database, Settings().database_url) as sessions, sessions() as s:
        has_evidence = await has_stels_binding_evidence(s)
        has_versions = has_evidence and await has_stels_track_history(s)
        roster = await s.get(StelsRosterRun, 1) if has_evidence else None
        active = await load_active_fleet(s, suffix_at=now)
        if plate is None:
            cards = {p: rows[0].code for p, rows in active.cards.items() if len(rows) == 1}
            query = select(MileageVehicle)
            if has_evidence:
                vehicles = (await s.execute(query.add_columns(StelsBindingEvidence).outerjoin(StelsBindingEvidence))).all()
            else:
                vehicles = [(vehicle, None) for vehicle in await s.scalars(query)]
            counts = Counter(vehicle.status for vehicle, _ in vehicles)
            admitted = [v for v, _ in vehicles if v.uid and v.status != "binding_review"]
            verified = [v for v, e in vehicles if current_gps_start(v, e, roster, now) is not None
                        and cards.get(v.plate) == card_code(v.vehicle_code or "")]
            lagging = sum(v.through is None or v.through < yesterday for v in verified)
            lines = [f"Всего госномеров в учёте: {len(vehicles)}.",
                     f"Допущено к сбору последним решением: {len(admitted)}.",
                     f"С актуальным подтверждением привязки: {len(verified)}.",
                     f"Проверка суток по {yesterday:%d.%m.%Y} выполнена для {len(verified) - lagging} "
                     f"из {len(verified)} с подтверждённой привязкой. Пропуски GPS считаются отдельно.",
                     f"Отстают: {lagging}."]
            if roster:
                lines.append(f"Реестр СТЕЛС от {_stamp(roster.checked_at)}. Трекеров без номера: {len(roster.unregistered_uids)}.")
            identity_run = await load_stels_identity_run(s)
            if identity_run and identity_run.last_full_check_at is not None:
                lines.append(f"Последняя полная проверка VIN для СТЕЛС прошла {_stamp(identity_run.last_full_check_at)}.")
            if not has_versions:
                lines.append("Суточные треки старой схемы доступны как история.")
            lines.extend(f"{_LABEL.get(key, key)} — {n}" for key, n in sorted(counts.items()))
            return lines
        plate = validated_plate(plate)
        if not plate:
            raise ValueError("Укажите полный госномер с регионом")
        row = await s.get(MileageVehicle, plate)
        if row is None:
            return [f"{plate} — машина ещё не зарегистрирована в учёте пробега."]
        evidence = await s.get(StelsBindingEvidence, plate) if has_evidence else None
        codes = active.codes(plate)
        gps_start = None
        if len(codes) == 1 and card_code(codes[0]) == card_code(row.vehicle_code or ""):
            gps_start = current_gps_start(row, evidence, roster, now)
            if has_versions and gps_start is not None:
                period = await s.get(StelsBindingPeriod, (plate, gps_start))
                if period and (period.valid_to is not None or period.uid != row.uid
                               or not await saved_period_trusted(s, period, active, now)):
                    gps_start = None
        title = _LABEL.get(row.status, row.status)
        if gps_start is None and row.status != "binding_review":
            title = "актуальная GPS-привязка не подтверждена"
        lines = [f"{plate} · {title}"]
        if row.detail:
            lines.append(row.detail)
        identity = None
        if row.uid and row.vehicle_code:
            identity = await load_stels_identity_metadata(s, plate, uid=row.uid, vehicle_code=row.vehicle_code)
        if identity is not None:
            basis = _IDENTITY_BASIS.get(identity.source)
            if basis:
                lines.append(f"Авто-сопоставление подтверждалось по {basis}.")
            lines.append(f"Последняя проверка авто-сопоставления прошла {_stamp(identity.last_confirmed_at)}.")
            check = ("Срок недельной проверки наступил" if _utc(identity.check_due_at) <= now
                     else "Следующая недельная проверка запланирована на")
            lines.append(f"{check} {_stamp(identity.check_due_at)}.")
            if identity.paused_at is not None:
                reason = f" {identity.pause_reason.rstrip('.')}." if identity.pause_reason else ""
                lines.append(f"Авто-сопоставление приостановлено {_stamp(identity.paused_at)}.{reason}")
        history, current = None, False
        strict = gps_start is None or bool(identity and not identity.paused_at and identity.source == "stels_vin_suffix")
        if len(codes) == 1 and card_code(codes[0]):
            history, current = await vehicle_history(sessions, plate, card_code(codes[0]), now=now, as_of=now)
        latest = history.readings[-1] if history and history.readings else None
        if latest is not None:
            measured = latest.measured_at
            label = measured.astimezone(MSK).strftime("%d.%m.%Y (без точного часа)") if latest.day_only else _stamp(measured)
            lines.append(f"Последний документированный одометр 1С — {latest.mileage} км, {label}.")
            # The daily projection may predate a repair, a correction or a new ТО.
            if current:
                lines.extend(confirmed_lines(history, require_identity=strict))
            else:
                lines.append(REGISTER_ISSUE)
        if gps_start is None and history and history.review:
            lines.append(f"Сверка данных 1С. {history.review[0]}")
        if (roster is not None and row.status == "binding_review"
                and "СТЕЛС, трекер" not in row.detail
                and "Госномер отсутствует в текущем реестре СТЕЛС." not in row.detail):
            lines.append("Поля спорной привязки на сверке до штатного обновления реестра СТЕЛС.")
        legacy_days, legacy_through, legacy_uids, legacy_uid = (await s.execute(
            select(func.count(), func.max(MileageDayRow.day), func.count(func.distinct(MileageDayRow.uid)),
                   func.min(MileageDayRow.uid)).where(MileageDayRow.plate == plate)
        )).one()
        ledger = MileageLedger(sessions)
        if legacy_days:
            lines.append(f"Исторические треки старой схемы: {legacy_days} суток по {legacy_through:%d.%m.%Y}.")
            legacy_cutoff = day_bounds(legacy_through)[1]
            legacy_anchor = next((r for r in reversed(history.readings) if r.gps_from < legacy_cutoff), None) if history else None
            if legacy_uids == 1 and legacy_anchor is not None:
                coverage = await ledger.distance(plate, legacy_uid, legacy_anchor.gps_from, legacy_cutoff)
                lines.append(f"Покрытие старого расчёта от замера 1С {_stamp(legacy_anchor.measured_at)} "
                             f"до {legacy_through:%d.%m.%Y} включительно. "
                             f"Пропущено {coverage.missing_days} суток, частичных {coverage.partial_days}.")
        if has_versions:
            closed = await s.scalar(select(func.count()).select_from(StelsBindingPeriod).where(
                StelsBindingPeriod.plate == plate, StelsBindingPeriod.valid_to.is_not(None),
            ))
            if closed:
                lines.append(f"Закрытых периодов связи в истории: {closed}.")
        if gps_start is None:
            if row.status != "binding_review":
                lines.append(GPS_BINDING_ISSUE)
            return lines
        lines.append(f"Действующая связь подтверждена с {_stamp(gps_start)}.")
        if not has_versions:
            lines.append("Доверенные версии суточных треков ещё недоступны на текущей схеме.")
            return lines
        if not row.through:
            return lines
        lines.append(f"Последняя проверка суток по {row.through:%d.%m.%Y}.")
        gps_day = gps_start.astimezone(MSK).date()
        restored = (await load_recovery(sessions, now, plate=plate)).get(plate)
        if gps_day > row.through and not restored:
            lines.append("После подтверждения привязки ещё нет завершённых GPS-суток.")
            return lines
        if latest is not None:
            base = latest.gps_from
            cutoff = day_bounds(row.through)[1]
            if base < cutoff:
                span = await measured_path(ledger, plate, row.uid, base, cutoff, gps_start,
                                           recovery=restored, horizon=cutoff)
                if span.segments:
                    lines.append(f"По доступным GPS-сегментам: +{span.km:.1f} км, покрытие {span.covered_seconds / 3600:.2f} ч.")
                    if (not (span.missing_days or span.partial_days) and not history.review
                            and (row.status == "tracked" or (restored and row.status == "partial"))):
                        lines.append(f"Расчётный пробег: {latest.mileage + span.km:.1f} км на {_stamp(span.last_at)}.")
                        if current:
                            lines.extend(estimated_lines(history, span.km, require_identity=strict))
                    else:
                        lines.append("Данных недостаточно для оценки общего пробега.")
                lines.append(f"Дней без пути с начала расчёта: {span.missing_days}, частичных: {span.partial_days}.")
                if span.gaps:
                    left, right = span.gaps[0]
                    lines.append(f"Первый непокрытый период: {_stamp(left)} — {_stamp(right)}.")
        days = await ledger.day_states(
            plate, row.uid, max(gps_day, row.through - timedelta(days=6)), row.through, binding_since=gps_start,
        )
        for day, state in sorted(days.items(), reverse=True):
            start, end = day_bounds(day)
            span = await ledger.distance(plate, row.uid, max(start, gps_start), end, binding_since=gps_start)
            value = f"{span.km:.1f} км" if span.segments else "путь неизвестен"
            status = state.status
            if (span.segments and (gps_start > start or span.partial_days)) or (not span.segments and status == "complete"):
                status = "partial"
            lines.append(f"{day:%d.%m}: {value} · {_LABEL.get(status, status)}")
        if days:
            comparisons = await s.scalars(select(MileageComparison).where(
                MileageComparison.plate == plate, MileageComparison.active.is_(True),
                MileageComparison.measured_at >= gps_start,
            ).order_by(MileageComparison.measured_at.desc()).limit(5))
            readings = {r.event_id: r for r in history.readings} if history and not history.review else {}
            for pair in comparisons:
                first, last = readings.get(pair.start_id), readings.get(pair.end_id)
                if (not first or not last or first.mileage != pair.start_km or last.mileage != pair.end_km
                        or first.gps_from < gps_start):
                    # A cached historical pair may depend on a revoked document.
                    # mileage-check --compare recomputes such pairs from the current proof.
                    continue
                result = "недостаточно покрытия"
                if pair.day_only:
                    result = "неизвестно время замера"
                elif pair.difference_km is not None:
                    result = f"расхождение {pair.difference_km:+.1f} км"
                lines.append(f"Сверка {pair.end_id}: {pair.start_km} → {pair.end_km} км, {result}. "
                             f"Пропуски: {pair.missing_days}, частичные сутки: {pair.partial_days}.")
        return lines


def mileage_status(plate: Annotated[str | None, typer.Argument()] = None,
                   database: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None):
    """Посмотреть состояние парка или подробный расчёт по одному госномеру."""
    try:
        for line in asyncio.run(_status(database, plate)):
            typer.echo(line)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    except SQLAlchemyError as exc:
        typer.echo(f"Не удалось прочитать таблицы пробега ({type(exc).__name__}).", err=True)
        raise typer.Exit(1) from None


async def _confirm_binding(database, plate, code, uid, effective_at, basis, previous_plate):
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(database.resolve())))
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        await confirm_stels_installation(
            sessions, plate, code.strip(), uid.strip(), effective_at=effective_at, basis=basis,
            now=datetime.now(UTC), previous_plate=previous_plate,
        )
    finally:
        await engine.dispose()


def mileage_confirm_binding(
    plate: Annotated[str, typer.Argument(help="Госномер машины, на которой установлен трекер.")],
    uid: Annotated[str, typer.Argument(help="UID установленного трекера СТЕЛС.")],
    card: Annotated[str, typer.Option("--card", help="Код карточки машины в 1С.")],
    effective_at: Annotated[str, typer.Option("--effective-at", help="Дата и время установки ISO. Без пояса — МСК.")],
    basis: Annotated[str, typer.Option("--basis", help="Ссылка на запись о фактической установке или переносе.")],
    database: Annotated[Path, typer.Option("--database", exists=True, dir_okay=False, help="Явно выбранная SQLite бота.")],
    previous_plate: Annotated[str | None, typer.Option("--previous-plate", help="Госномер прежней машины при переносе.")] = None,
):
    """Зафиксировать подтверждённую установку. Сверка текущего реестра выполняется при следующем сборе."""
    try:
        if len(effective_at.strip()) <= 10:
            raise ValueError("Укажите фактические дату и время установки")
        moment = _moment(effective_at.strip())
        plate_key = validated_plate(plate)
        old_plate = validated_plate(previous_plate) if previous_plate else None
        if not plate_key or (previous_plate and not old_plate):
            raise ValueError("Укажите полный госномер с регионом")
        asyncio.run(_confirm_binding(database, plate_key, card, uid, moment, basis, old_plate))
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except SQLAlchemyError as exc:
        typer.echo(f"Не удалось сохранить подтверждение привязки ({type(exc).__name__}).", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Подтверждение установки сохранено для {plate_key} с {_stamp(moment)}.")
