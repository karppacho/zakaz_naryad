"""Incremental mileage calculation in a separate local test database."""

import asyncio
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
from sqlalchemy import URL, inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.active_fleet import load_active_fleet
from zakaz.config import Settings
from zakaz.maintenance_source import VehicleAnchors, load_mileage_readings
from zakaz.maintenance_store import MaintenanceCursorRow, MaintenanceStore
from zakaz.mileage_fleet import (
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsRosterRun,
    _utc,
    current_gps_start,
    has_stels_binding_evidence,
    has_stels_track_history,
)
from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.stels import GpsPoint, StelsClient, StelsError, track_distance
from zakaz.stels_binding_trust import binding_identities, gps_period_has_proof
from zakaz.stels_identity import (
    IdentityCatalogCard,
    StelsIdentityMatch,
    build_catalog_index,
    build_identity_profiles,
    cached_identity_is_current,
    label_plates,
    official_identity_agrees,
)
from zakaz.stels_identity_cache import load_stels_identity_run
from zakaz.stels_observation import last_observations, observed_proof


def match_objects(objects):
    by_plate, by_uid = defaultdict(set), defaultdict(set)
    for item in objects:
        plate = validated_plate(item.plate)
        if plate:
            by_plate[plate].add(item.uid)
            by_uid[item.uid].add(plate)
    matches = {}
    for plate, uids in by_plate.items():
        if len(uids) == 1:
            uid = next(iter(uids))
            if len(by_uid[uid]) == 1:
                matches[plate] = uid
    return matches


def _plate_evidence(objects):
    fields = defaultdict(lambda: (set(), set(), set()))
    trackers = defaultdict(set)
    for obj in objects:
        registered, names, aliases = fields[obj.uid]
        plate = validated_plate(obj.plate)
        observed_registration = {plate} if plate else label_plates(obj.plate)
        observed_names = label_plates(obj.name)
        observed_aliases = label_plates(obj.custom_name)
        registered.update(observed_registration)
        names.update(observed_names)
        aliases.update(observed_aliases)
        for observed_plate in observed_registration | observed_names | observed_aliases:
            trackers[observed_plate].add(obj.uid)
    return fields, trackers


def stels_binding_details(objects):
    """Keep the normalized plate evidence rather than arbitrary tracker labels."""
    fields, trackers = _plate_evidence(objects)
    details = {}
    for plate, uids in trackers.items():
        lines = []
        for uid in sorted(uids):
            registered, names, aliases = fields[uid]
            suffix = "".join(ch for ch in uid if ch.isascii() and ch.isalnum())[-8:]
            tracker = f"трекер …{suffix}" if suffix else "трекер"
            listed = ", ".join(sorted(registered)) or "номер не указан"
            name = ", ".join(sorted(names)) or "номер не указан"
            alias = ", ".join(sorted(aliases)) or "номер не указан"
            lines.append(f"СТЕЛС, {tracker}. В поле госномера {listed}. В названии {name}. В псевдониме {alias}.")
        details[plate] = " ".join(lines)
    return details


def verified_object_bindings(objects, matches, *, active=None):
    """Require the tracker labels and plate field to identify the same unique UID."""
    fields, trackers = _plate_evidence(objects)
    verified = set()
    profiles = build_identity_profiles(objects) if active else {}
    for plate, uid in matches.items():
        if not uid.strip():
            continue
        registered, names, aliases = fields[uid]
        card = active.unique(plate) if active else None
        if card and card.vin and (uid not in profiles or not profiles[uid].vin_agrees(card.vin)):
            continue
        if registered == (names | aliases) == {plate} and trackers[plate] == {uid}:
            verified.add(plate)
    return verified


def stels_client(settings: Settings):
    if not settings.stels_username or not settings.stels_password:
        raise ValueError("Укажите учётную запись STELS в настройках")
    return StelsClient(settings.stels_base_url, settings.stels_username.get_secret_value(),
                       settings.stels_password.get_secret_value())


async def catch_up(store, client, anchor, uid, until, *, windows, binding_since):
    key = f"{anchor.plate}:{binding_since.isoformat()}"
    cursor = await store.get_cursor(key)
    if cursor is None or (cursor.uid, cursor.anchor_at, cursor.anchor_km) != (
        uid, anchor.measured_at, anchor.mileage
    ):
        cursor = await store.reset_cursor(key, uid, anchor.measured_at, anchor.mileage, cursor)
    for _ in range(windows):
        if cursor is None or cursor.through >= until:
            break
        end = min(cursor.through + timedelta(days=1), until)
        points = await client.positions(uid, cursor.through, end)
        previous = GpsPoint(*cursor.last_point) if cursor.last_point else None
        delta, last = track_distance(points, previous)
        last_point = (last.time, last.lat, last.lon, last.stopped) if last else None
        cursor = await store.advance_cursor(cursor, end, delta, last_point)
    return cursor


@dataclass(frozen=True)
class MileageResult:
    plate: str
    anchor_km: int
    distance_km: float
    through: datetime
    point_at: datetime | None
    current_window: bool


async def sync_mileage(source, store, client, until, *, windows=7, checked_at=None):
    async with source() as session:
        if not await has_stels_binding_evidence(session):
            raise ValueError("Для тестового расчёта нужна база с подтверждёнными привязками СТЕЛС")
        roster = await session.get(StelsRosterRun, 1)
        run = await load_stels_identity_run(session)
        if run and (not roster or _utc(run.checked_at) > _utc(roster.checked_at)):
            return 0, [], 0
        candidates = (await session.execute(select(MileageVehicle, StelsBindingEvidence)
                                            .join(StelsBindingEvidence))).all()
        identities = await binding_identities(session)
        observations = await last_observations(session)
        active = await load_active_fleet(session, suffix_at=checked_at or until)
        periods = {}
        if await has_stels_track_history(session):
            for period in await session.scalars(select(StelsBindingPeriod).where(StelsBindingPeriod.valid_to.is_(None))):
                periods[period.plate, period.uid, card_code(period.vehicle_code), _utc(period.valid_from)] = period
    current = {}
    for vehicle, evidence in candidates:
        code = card_code(vehicle.vehicle_code or "")
        if code and active.codes(vehicle.plate) == [code]:
            start = current_gps_start(vehicle, evidence, roster, until)
            if start is not None:
                current[vehicle.plate] = (vehicle.uid, vehicle.vehicle_code, start)
    if not current:
        return 0, [], 0
    objects = await client.list_objects()
    matches = match_objects(objects)
    verified = verified_object_bindings(objects, matches, active=active)
    checked_at = checked_at if checked_at is not None else until
    profiles = build_identity_profiles(objects) if identities else {}
    counts = Counter(obj.uid for obj in objects)
    catalog = build_catalog_index(
        IdentityCatalogCard(plate, car.code, car.vin) for plate, rows in active.cards.items() for car in rows
    ) if identities else {}
    confirmed = {}
    for plate, (uid, code, start) in current.items():
        direct = plate in verified and matches.get(plate) == uid
        claims = identities.get((plate, uid, card_code(code)), ())
        if len(claims) > 1:
            continue
        identity = claims[0] if claims else None
        period = periods.get((plate, uid, card_code(code), start))
        if period:
            proof = observed_proof(period, observations.get(plate), active.unique(plate), roster.checked_at)
            if not proof or not gps_period_has_proof(proof, claims):
                continue
        if identity is None:
            if direct:
                confirmed[plate] = current[plate]
            continue
        if identity.source == "stels_vin_suffix" and period is None:
            continue
        match = StelsIdentityMatch(uid=uid, plate=plate, car_code=code, vin=identity.vin, source=identity.source)
        profile = profiles.get(uid)
        card = active.unique(plate)
        if direct and card and (not card.vin or card.vin == match.vin) and official_identity_agrees(match, profile):
            confirmed[plate] = current[plate]
        elif (identity.paused_at is None and _utc(identity.check_due_at) > checked_at and counts[uid] == 1
              and (identity.source != "stels_vin_suffix" or active.suffix_is_unique(identity.vin))
              and cached_identity_is_current(match, profile, identity.fingerprint, catalog)):
            confirmed[plate] = current[plate]
    histories = await load_mileage_readings(source, vehicle_codes={p: card_code(v[1]) for p, v in confirmed.items()}, now=until)
    results = []
    failed = 0
    for plate, (uid, _, start) in confirmed.items():
        history = histories.get(plate)
        if not history or not history.readings or history.review or history.readings[-1].gps_from < start:
            continue
        base = history.readings[-1]
        anchor = VehicleAnchors(plate, base.mileage, base.gps_from, {})
        try:
            cursor = await catch_up(store, client, anchor, uid, until, windows=windows, binding_since=start)
        except StelsError:
            failed += 1
            continue
        if cursor is not None:
            results.append(MileageResult(plate, cursor.anchor_km, cursor.distance_km, cursor.through,
                                         cursor.last_point[0] if cursor.last_point else None,
                                         cursor.through >= until))
        else:
            failed += 1
    return len(confirmed), results, failed


@asynccontextmanager
async def open_tracking_store(state_path: Path, source_path: Path):
    state_path = state_path.resolve()
    if state_path == source_path.resolve() or (state_path.exists() and state_path.samefile(source_path)):
        raise ValueError("Для расчёта укажите отдельный файл, отличный от базы 1С")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(state_path)))
    try:
        async with engine.begin() as connection:
            tables = await connection.run_sync(lambda conn: set(inspect(conn).get_table_names()))
            if tables - {MaintenanceCursorRow.__tablename__}:
                raise ValueError("Выбранный файл уже содержит другие таблицы")
            await connection.run_sync(lambda conn: MaintenanceCursorRow.__table__.create(conn, checkfirst=True))
        yield MaintenanceStore(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


async def _sync_command(database, state, days):
    from zakaz.mileage_check import readonly_sessions

    settings = Settings()
    checked_at = datetime.now(UTC)
    until = checked_at - timedelta(minutes=5)
    async with (stels_client(settings) as client,
                readonly_sessions(database, settings.database_url) as source,
                open_tracking_store(state, database) as store):
        return await sync_mileage(source, store, client, until, windows=days, checked_at=checked_at)


def mileage_sync(
    database: Annotated[Path, typer.Option(exists=True, dir_okay=False, help="Локальная база бота с историей 1С.")],
    state: Annotated[Path, typer.Option(help="Отдельный SQLite-файл тестового расчёта.")] =
        Path(".private/stels-test/mileage.sqlite3"),
    days: Annotated[int, typer.Option(min=1, max=7, help="Сколько суток догрузить на машину за запуск.")] = 7,
):
    """Обновить тестовый расчёт пробега для совпавших машин парка."""
    try:
        mapped, results, failed = asyncio.run(_sync_command(database, state, days))
    except (ValueError, StelsError) as exc:
        raise typer.BadParameter(str(exc)) from None
    except SQLAlchemyError:
        raise typer.BadParameter("Не удалось открыть базу или сохранить тестовый расчёт") from None
    typer.echo(f"Подтверждённых привязок STELS: {mapped}. Машин с расчётом: {len(results)}. Ошибок: {failed}.")
    zone = ZoneInfo("Europe/Moscow")
    for row in results:
        through = row.through.astimezone(zone).strftime("%d.%m.%Y %H:%M")
        status = "период обработан" if row.current_window else "продолжится при следующем запуске"
        if row.distance_km > 0 and row.point_at is not None:
            point = row.point_at.astimezone(zone).strftime("%d.%m.%Y %H:%M")
            estimate = f"1С {row.anchor_km} км, по доступным GPS-сегментам +{row.distance_km:.2f} км, до {point} МСК"
        elif row.point_at:
            estimate = f"отметка 1С {row.anchor_km} км, точки получены, пройденный путь пока не подтверждён"
        else:
            estimate = f"отметка 1С {row.anchor_km} км, пригодных GPS-точек нет"
        typer.echo(f"{row.plate} · {estimate}. До {through} МСК, {status}.")
    if failed:
        raise typer.Exit(1)
