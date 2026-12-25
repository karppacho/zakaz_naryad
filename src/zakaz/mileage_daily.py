"""Close Moscow business days, reconcile late odometer readings and resume missed work."""
import asyncio
import sqlite3
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from zakaz.active_fleet import load_active_fleet
from zakaz.fill_jobs import lock_sqlite_writer
from zakaz.maintenance_monitor import match_objects, stels_binding_details, verified_object_bindings
from zakaz.maintenance_source import ReadingHistory, load_mileage_readings
from zakaz.mileage_day import day_bounds, fetch_day
from zakaz.mileage_fleet import (
    AUTO_IDENTITY_BASIS,
    AUTOMATIC_BASES,
    FULL_VIN_BASIS,
    GPS_BINDING_ISSUE,
    ROSTER_BASIS,
    ROSTER_MAX_AGE,
    SUFFIX_BASIS,
    MileageComparison,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsRosterRun,
    has_stels_binding_evidence,
    has_stels_track_history,
)
from zakaz.mileage_ledger import MileageDayRow, MileageLedger, StelsTrackVersion
from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.stels import StelsError, StelsHttpError
from zakaz.stels_assignment import load_assignments
from zakaz.stels_baseline import BASELINE_KEY
from zakaz.stels_identity_cache import resolve_stels_identity_cache, stels_identity_run_is_current
from zakaz.stels_observation import (
    Observation,
    close_observed_period,
    consecutive,
    has_observations,
    last_observations,
    record_observation,
)
from zakaz.stels_recovery import after_claim, load_recovery, measured_path
from zakaz.storage import ServiceMeta

MSK = ZoneInfo("Europe/Moscow")
DAY = timedelta(days=1)


class MileageDatabaseError(SQLAlchemyError):
    """The failed stage and driver code, without SQL, parameters or driver messages."""

    def __init__(self, stage: str, error: Exception):
        self.stage = stage
        source = error.orig if isinstance(error, DBAPIError) else error
        self.sqlite_errorcode = None
        self.sqlite_errorname = None
        if isinstance(source, sqlite3.Error):
            code = getattr(source, "sqlite_errorcode", None)
            name = getattr(source, "sqlite_errorname", None)
            if type(code) is int:
                self.sqlite_errorcode = code
                if isinstance(name, str) and name.startswith("SQLITE_") and getattr(sqlite3, name, None) == code:
                    self.sqlite_errorname = name
        detail = (
            f", {self.sqlite_errorname or 'SQLite'} ({self.sqlite_errorcode})"
            if self.sqlite_errorcode is not None else ""
        )
        super().__init__(f"Ошибка базы при учёте пробега: {stage}, {type(error).__name__}{detail}.")


@asynccontextmanager
async def _database_stage(stage, writer=None):
    try:
        async with (writer if writer is not None else nullcontext()):
            yield
    except MileageDatabaseError:
        raise  # Keep the more specific stage from a nested block.
    except (SQLAlchemyError, sqlite3.Error) as error:
        # Suppress the original traceback; its driver message may contain vehicle data.
        raise MileageDatabaseError(stage, error) from None


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def due_days(since: date, yesterday: date, states, now, budget):
    """Reserve independent slots for yesterday, downtime, late packets and old gaps."""
    if since > yesterday:
        return []
    days = [yesterday - i * DAY for i in range((yesterday - since).days + 1)]
    missing = [d for d in days if d not in states]
    recent, gaps = [], []
    for d, state in states.items():
        age = (yesterday - d).days
        waited = now - _utc(state.checked_at)
        if age < 3 and waited >= timedelta(hours=20):
            recent.append(d)
        elif state.status != "complete" and waited >= (7 if age < 90 else 30) * DAY:
            gaps.append(d)
    recent.sort(reverse=True)
    gaps.sort(key=lambda d: (_utc(states[d].checked_at), d))
    order = list(dict.fromkeys(missing[:1] + recent[:1] + gaps[:1] + missing + recent + gaps))
    return order[:budget]


async def _lock_bindings(session):
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(315, 1)"))
    else:
        await lock_sqlite_writer(session)


async def _other_owners(session, plate, uid, code):
    # Apply exactly the same whitespace rules to current and historical IDs.
    # Read under the binding lock, not from the pre-collection snapshot.
    claims = await session.execute(select(
        MileageVehicle.plate, MileageVehicle.uid, MileageVehicle.vehicle_code,
    ).where(MileageVehicle.plate != plate))
    key = card_code(code)
    return [p for p, device, stored in claims if device == uid or card_code(stored or "") == key]


async def _open_period(session, plate):
    return await session.scalar(select(StelsBindingPeriod).where(
        StelsBindingPeriod.plate == plate, StelsBindingPeriod.valid_to.is_(None)
    ))


async def confirm_stels_installation(
    sessions, plate, code, uid, *, effective_at, basis, now, previous_plate=None,
):
    """Record an explicitly verified installation. The next roster must still corroborate it."""
    if (validated_plate(plate) != plate or not card_code(code) or not uid or len(uid) > 128 or not basis.strip()
            or basis.strip() in AUTOMATIC_BASES
            or (previous_plate is not None and
                (validated_plate(previous_plate) != previous_plate or previous_plate == plate))
            or effective_at.utcoffset() is None or now.utcoffset() is None or effective_at > now):
        raise ValueError("Для подтверждения установки нужны машина, UID, время и основание")
    effective_at, now = _utc(effective_at), _utc(now)
    async with sessions.begin() as s:
        if not await has_stels_track_history(s):
            raise ValueError("Нет таблиц истории привязок СТЕЛС")
        await _lock_bindings(s)
        codes = (await load_active_fleet(s)).codes(plate)
        if len(codes) != 1 or card_code(codes[0]) != card_code(code):
            raise ValueError("Карточка 1С для нового госномера не подтверждена")
        code = codes[0]
        target = await s.get(MileageVehicle, plate, with_for_update=True)
        existing = await _open_period(s, plate)
        if existing and (existing.uid, card_code(existing.vehicle_code), _utc(existing.valid_from), existing.basis) == (
            uid, code, effective_at, basis.strip()
        ):
            return
        owners = [await s.get(MileageVehicle, p) for p in await _other_owners(s, plate, uid, code)]
        if owners and (len(owners) != 1 or owners[0].plate != previous_plate or owners[0].uid != uid):
            raise ValueError("Укажите подтверждённого предыдущего владельца трекера")
        if previous_plate is not None and not owners:
            raise ValueError("Прежняя привязка трекера не найдена")
        for prior in (target, *owners):
            if prior is not None and _utc(prior.checked_at) > now:
                raise ValueError("Привязка уже обновлена после выбранной даты проверки")
        for owner_plate in (plate, *(owner.plate for owner in owners)):
            period = await _open_period(s, owner_plate)
            if period is not None:
                if effective_at <= _utc(period.valid_from):
                    raise ValueError("Дата переноса пересекается с началом прежней привязки")
                period.valid_to = effective_at
        await s.flush()
        overlapping = await s.execute(select(
            StelsBindingPeriod.plate, StelsBindingPeriod.uid, StelsBindingPeriod.vehicle_code,
        ).where(
            or_(StelsBindingPeriod.valid_to.is_(None), StelsBindingPeriod.valid_to > effective_at),
        ))
        if any(p == plate or device == uid or card_code(stored) == code for p, device, stored in overlapping):
            raise ValueError("Период установки пересекается с ранее подтверждённой привязкой")
        for owner in owners:
            owner.uid = None
            owner.status = "binding_review"
            owner.detail = "Установка этого трекера подтверждена на другой машине."
            owner.checked_at = now
            evidence = await s.get(StelsBindingEvidence, owner.plate)
            if evidence:
                evidence.verified_at = evidence.verified_since = None
        if target is None:
            target = MileageVehicle(plate=plate, since=effective_at.astimezone(MSK).date())
            s.add(target)
        target.uid, target.vehicle_code = uid, code
        target.checked_at, target.status, target.detail = now, "pending", ""
        target.through = target.gps_km = target.as_of = None
        target.reading_km = target.reading_at = None
        target.day_only = False
        target.missing_days = target.partial_days = 0
        target.services = {}
        await s.flush()
        evidence = await s.get(StelsBindingEvidence, plate)
        if evidence is None:
            evidence = StelsBindingEvidence(plate=plate)
            s.add(evidence)
        evidence.verified_at = evidence.seen_at = None
        evidence.verified_since = effective_at
        s.add(StelsBindingPeriod(plate=plate, vehicle_code=code, uid=uid, valid_from=effective_at, basis=basis.strip()))


async def _claim(sessions, plate, code, uid, since, now, problem, *, present=False, binding_verified=False,
                 save_evidence=False, save_period=False, roster_detail="", basis=ROSTER_BASIS,
                 guard_identity_run=False, observed=None, vin=None, accepted=False):
    """The original binding survives temporary ambiguity, identity changes and outages."""
    async with sessions.begin() as s:
        await _lock_bindings(s)
        if guard_identity_run and not await stels_identity_run_is_current(s, now):
            raise StelsError("Более свежий сбор уже проверяет привязки СТЕЛС.")
        insert = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
        await s.execute(insert(MileageVehicle).values(
            plate=plate, since=since, checked_at=now, status="pending",
        ).on_conflict_do_nothing(index_elements=["plate"]))
        vehicle = await s.get(MileageVehicle, plate, with_for_update=True)
        if _utc(vehicle.checked_at) > now:
            return None
        vehicle.checked_at = now
        if code and vehicle.vehicle_code and card_code(vehicle.vehicle_code) == card_code(code):
            code = vehicle.vehicle_code  # keep the persisted spelling, including cache/period keys
        # A previous owner may have released its UID. A different VIN or UID
        # on that plate is not permission to inherit kilometres.
        if (not problem and observed and not observed.matches(plate, uid, code, vin)
                and (not vehicle.uid or (vehicle.uid == observed.uid and vehicle.vehicle_code
                     and card_code(vehicle.vehicle_code) == observed.vehicle_code))):
            problem = "После изменения VIN или трекера нужна проверка принадлежности машины."
        if not problem and vehicle.uid and (vehicle.uid != uid or vehicle.vehicle_code != code):
            problem = "Изменилась карточка 1С или трекер STELS. Проверьте привязку."
        if not problem and vehicle.uid is None and vehicle.vehicle_code is not None:
            problem = "После переноса трекера требуется подтверждение новой установки."
        if not problem and (not code or not card_code(code) or not uid):
            problem = "Отсутствует код машины 1С или идентификатор STELS. Проверьте привязку."
        if not problem:
            owners = await _other_owners(s, plate, uid, code)
            if owners:
                problem = f"Карточка 1С или трекер STELS уже привязаны к {owners[0]}. Проверьте привязку."
        gps_start = None
        if save_evidence:
            evidence = await s.get(StelsBindingEvidence, plate)
            if evidence is None:
                evidence = StelsBindingEvidence(plate=plate)
                s.add(evidence)
            evidence.seen_at = now if present else None
            period = await _open_period(s, plate) if save_period else None
            previous = _utc(evidence.verified_at) if evidence.verified_at is not None else None
            still_current = previous is not None and now - previous <= ROSTER_MAX_AGE
            manual_pending = (period is not None and period.basis not in AUTOMATIC_BASES
                              and vehicle.status == "pending" and previous is None)
            # A change of validation method is not a physical transfer. Preserve
            # the storage key only across consecutive checks of the exact identity.
            automatic = period is not None and period.basis in AUTOMATIC_BASES
            continuous = bool(
                automatic and observed and previous and observed.checked_at == previous
                and observed.binding_since == _utc(period.valid_from)
                and observed.matches(plate, uid, code, vin)
                and basis != AUTO_IDENTITY_BASIS and observed.basis != AUTO_IDENTITY_BASIS
                and period.basis != AUTO_IDENTITY_BASIS and consecutive(previous, now)
            )
            if automatic and (observed or accepted) and previous and not consecutive(previous, now):
                still_current = False
            if (automatic and accepted and not observed and previous and previous < now
                    and vin and basis != AUTO_IDENTITY_BASIS):
                # Newly available VIN proof cannot be backdated into the approved snapshot.
                still_current = False
            changed_basis = automatic and period.basis != basis and not continuous
            if problem or not binding_verified or changed_basis or not (still_current or manual_pending):
                if period is not None:
                    period.valid_to = max(_utc(period.valid_from), previous or _utc(period.valid_from))
                    if observed:
                        await close_observed_period(s, period, now=now)
                evidence.verified_since = None
                evidence.verified_at = None
            if not problem and binding_verified:
                gps_start = _utc(evidence.verified_since) if evidence.verified_since is not None else now
                evidence.verified_since = gps_start
                if save_period and (period is None or period.valid_to is not None):
                    existing = await s.get(StelsBindingPeriod, (plate, gps_start))
                    if existing is None:
                        s.add(StelsBindingPeriod(plate=plate, vehicle_code=code, uid=uid,
                                                 valid_from=gps_start, basis=basis))
                    elif (existing.uid == uid and card_code(existing.vehicle_code) == card_code(code)
                          and existing.basis == basis):
                        existing.valid_to = None
                    else:
                        raise ValueError("В это время уже началась привязка другого трекера")
        if problem:
            vehicle.status, vehicle.detail = "binding_review", " ".join(filter(None, (problem, roster_detail)))
            return None
        vehicle.uid, vehicle.vehicle_code = uid, code
        if vehicle.status == "binding_review":
            vehicle.status, vehicle.detail = "pending", ""
        vehicle.since = min(vehicle.since, since)
        return gps_start if save_evidence else vehicle.since


def _service_history(history):
    values = {}
    for reading in history.readings:
        for unit in reading.services:
            values[unit] = {"document": reading.event_id, "km": reading.mileage,
                            "at": reading.measured_at.isoformat()}
    for unit in history.uncertain_services:
        values.setdefault(unit, {})["review"] = True
    return values


async def _archive_floors(sessions):
    # The acceptance decision covers the past, but cannot create GPS data
    # before the first stored track. Avoid thousands of empty comparisons.
    starts = {}
    async with sessions() as session:
        for table in (MileageDayRow, StelsTrackVersion):
            query = select(table.plate, table.uid, func.min(table.day)).group_by(table.plate, table.uid)
            for plate, uid, day in await session.execute(query):
                first = day_bounds(day)[0]
                starts[plate, uid] = min(first, starts.get((plate, uid), first))
    return starts


async def _comparisons(ledger, plate, uid, readings, gps_start, cutoff, recovery=None, *, first_track=None):
    result = []
    for previous, current in zip(readings, readings[1:]):
        if (previous.gps_from >= current.gps_from or current.gps_from > cutoff
                or (first_track is not None and current.gps_from <= first_track)):
            continue
        if gps_start is None:
            continue
        if previous.gps_from < gps_start:
            if not recovery or not any(w.start < current.gps_from and w.end > previous.gps_from
                                       for w in recovery.prior(gps_start)):
                continue
            span = await measured_path(ledger, plate, uid, previous.gps_from, current.gps_from, gps_start,
                                       recovery=recovery, horizon=cutoff)
        else:
            span = await ledger.distance(plate, uid, previous.gps_from, current.gps_from, binding_since=gps_start)
        km = span.km if span.segments else None
        comparable = not (previous.day_only or current.day_only or span.missing_days or span.partial_days)
        difference = previous.mileage + km - current.mileage if comparable and km is not None else None
        result.append(dict(end_id=current.event_id, start_id=previous.event_id, start_km=previous.mileage,
                           end_km=current.mileage, measured_at=current.measured_at, gps_km=km,
                           difference_km=difference, missing_days=span.missing_days, partial_days=span.partial_days,
                           units=list(current.services), day_only=previous.day_only or current.day_only))
    return result


async def _refresh(sessions, ledger, plate, uid, history, gps_start, yesterday, now, errors, *,
                   recovery=None, observation=None, first_track=None, writer=None):
    cutoff = day_bounds(yesterday)[1]
    readings = tuple(r for r in history.readings if r.gps_from <= now)
    base = readings[-1] if readings else None
    span = None
    if base and gps_start is not None and recovery and base.gps_from < cutoff:
        span = await measured_path(ledger, plate, uid, base.gps_from, cutoff, gps_start,
                                   recovery=recovery, horizon=cutoff)
    elif base and gps_start is not None and max(base.gps_from, gps_start) < cutoff:
        span = await ledger.distance(
            plate, uid, max(base.gps_from, gps_start), cutoff, binding_since=gps_start,
        )
    km = span.km if span and span.segments else None
    status = "tracked"
    detail = list(history.review)
    if errors:
        detail.append("STELS не вернул запрошенные сутки. Повтор при следующем запуске.")
    if history.review:
        status = "reading_review"
    elif not base:
        status = "awaiting_reading"
    elif errors:
        status = "stels_error"
    elif span is None or span.missing_days or span.partial_days or (not recovery and base.gps_from < gps_start):
        status = "partial"
    pairs = await _comparisons(ledger, plate, uid, readings, gps_start, cutoff, recovery, first_track=first_track)
    async with _database_stage("save_vehicle", writer), sessions.begin() as s:
        await _lock_bindings(s)
        if recovery and not set(recovery.proofs).issubset(await load_assignments(s, plate=plate)):
            raise StelsError("За время расчёта отозвано подтверждение установки СТЕЛС. Повторите сбор.")
        row = await s.get(MileageVehicle, plate, with_for_update=True)
        if row is None or _utc(row.checked_at) != now or row.uid != uid or row.status == "binding_review":
            return
        row.status, row.detail = status, " ".join(detail)
        if gps_start is not None:
            evidence = await s.get(StelsBindingEvidence, plate)
            if evidence is None or evidence.verified_since is None or _utc(evidence.verified_since) != gps_start:
                return
            evidence.verified_at = now
            if observation is not None:
                await record_observation(s, observation)
        row.through, row.gps_km = yesterday, km
        row.reading_km = base.mileage if base else None
        row.reading_at = base.measured_at if base else None
        row.day_only = bool(base and base.day_only)
        row.as_of = (span.last_at if span and span.segments else None) or row.reading_at
        row.missing_days = span.missing_days if span else 0
        row.partial_days = span.partial_days if span else 0
        row.services = _service_history(history)
        await s.execute(update(MileageComparison).where(MileageComparison.plate == plate).values(active=False))
        for values in pairs:
            await s.merge(MileageComparison(plate=plate, active=True, **values))


async def _finish_roster(sessions, unregistered, now, *, guard_identity_run=False):
    table = StelsRosterRun
    async with sessions.begin() as s:
        if guard_identity_run:
            await _lock_bindings(s)
            if not await stels_identity_run_is_current(s, now):
                raise StelsError("Более свежий сбор уже проверяет привязки СТЕЛС.")
        insert = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
        values = {"checked_at": now, "unregistered_uids": sorted(unregistered)}
        await s.execute(insert(table).values(id=1, **values).on_conflict_do_update(
            index_elements=[table.id], set_=values, where=table.checked_at <= now,
        ))


async def run_daily(sessions, client, *, now=None, days_per_car=4, concurrency=3):
    now = now or datetime.now(UTC)
    if now.utcoffset() is None or days_per_car < 1 or concurrency < 1:
        raise ValueError("Неверное время или лимит обработки")
    now = now.astimezone(UTC)
    yesterday = now.astimezone(MSK).date() - DAY
    objects = await client.list_objects()
    mapped = match_objects(objects)
    binding_details = stels_binding_details(objects)
    registered = [(obj.uid, plate) for obj in objects if (plate := validated_plate(obj.plate))]
    present = {plate for _, plate in registered}
    async with _database_stage("load_catalog"), sessions() as s:
        sqlite = s.get_bind().dialect.name == "sqlite"
        save_evidence = await has_stels_binding_evidence(s)
        save_period = save_evidence and await has_stels_track_history(s)
        if not present and (not objects or not save_evidence):
            raise StelsError("В списке STELS нет машин с распознаваемым госномером. Проверьте доступ к парку.")
        track_identities = save_period and await has_observations(s)
        observations = await last_observations(s) if track_identities else {}
        accepted = track_identities and await s.get(ServiceMeta, BASELINE_KEY) is not None
        active = await load_active_fleet(s, suffix_at=now)
        fleet = {plate: active.codes(plate) for plate in active.cards}
        vins = {(plate, car.code): car.vin for plate, rows in active.cards.items() for car in rows}
        enrolled = set(await s.scalars(select(MileageVehicle.plate)))
    if not fleet:
        raise ValueError("В локальном справочнике 1С нет машин. Проверьте обновление справочника.")
    # Validate old attestations against the last *completed* registry, not a half-written new one.
    async with _database_stage("load_trusted_history"):
        recovery = await load_recovery(sessions, now) if save_period else {}
        floors = await _archive_floors(sessions) if accepted else {}
    verified = verified_object_bindings(objects, mapped, active=active)
    async with _database_stage("reconcile_registry"):
        auto = await resolve_stels_identity_cache(
            sessions, objects, fleet, now, vins=vins, suffix_check=active.suffix_check,
            transfer_fleet=active if observations else None,
        ) if save_period else None
    if auto is not None:
        if auto.obsolete:
            raise StelsError("Уже начался сбор СТЕЛС с более свежими данными.")
        mapped.update(auto.mapped)
        present.update(auto.mapped)
        verified.update(auto.mapped)
        verified.difference_update(auto.blocked)
    unregistered = set()
    if save_evidence:
        unregistered = {obj.uid for obj in objects} - {uid for uid, _ in registered}
        if auto is not None:
            unregistered.difference_update(auto.mapped.values())
    plates = sorted((present if save_evidence else present & fleet.keys()) | enrolled)
    codes_by_plate = {plate: codes[0] for plate, codes in fleet.items() if len(codes) == 1}
    async with _database_stage("load_readings"):
        histories = await load_mileage_readings(sessions, plates=plates, now=now, vehicle_codes=codes_by_plate)
    ledger = MileageLedger(sessions)
    sem = asyncio.Semaphore(concurrency)
    # SQLite already serializes writes. Queue this run's writers before they consume busy_timeout.
    # Don't hold the gate during GPS requests or read-only calculations; PostgreSQL keeps its own locks.
    writer = asyncio.Lock() if sqlite else None
    stats = dict(vehicles=0, binding_review=len(unregistered), stored=0, no_data=0, errors=0)

    async def one(plate):
        async with sem:
            codes, uid = fleet.get(plate, []), mapped.get(plate)
            history = histories.get(plate)
            known = [r for r in history.readings if r.gps_from <= now] if history else []
            since = min(yesterday, known[-1].gps_from.astimezone(MSK).date()) if known else yesterday
            problem = ""
            if auto is not None and plate in auto.blocked:
                problem = auto.details.get(plate) or GPS_BINDING_ISSUE
            elif len(codes) != 1:
                problem = f"Проверьте карточку машины в 1С. Найдено карточек по госномеру: {len(codes)}."
            elif uid is None:
                problem = "В STELS нет однозначной связи между госномером и трекером."
            elif plate not in verified:
                problem = GPS_BINDING_ISSUE
            basis = ROSTER_BASIS
            if auto is not None and plate in auto.mapped:
                basis = FULL_VIN_BASIS
                if plate in auto.suffix_plates:
                    card = active.unique(plate)
                    basis = (SUFFIX_BASIS if card and card.vin and active.suffix_is_unique(card.vin)
                             else AUTO_IDENTITY_BASIS)
            car = active.unique(plate)
            vin = car.vin if car else None
            async with _database_stage("claim_binding", writer):
                claimed = await _claim(
                    sessions, plate, codes[0] if len(codes) == 1 else None, uid, since, now,
                    problem, present=plate in present, binding_verified=plate in verified,
                    save_evidence=save_evidence, save_period=save_period, guard_identity_run=auto is not None,
                    basis=basis, observed=observations.get(plate), vin=vin, accepted=accepted,
                    roster_detail=binding_details.get(plate, "Госномер отсутствует в текущем реестре СТЕЛС."),
                )
            if claimed is None:
                stats["binding_review"] += 1
                return
            stats["vehicles"] += 1
            if history is None:
                history = ReadingHistory((), ())
            async with _database_stage("save_readings", writer):
                await ledger.save_readings(plate, history.readings, checked_at=now)
            gps_start = claimed if save_evidence else None
            start_day = claimed.astimezone(MSK).date() if gps_start is not None else yesterday
            track_identity = gps_start if save_period else None
            async with _database_stage("load_track_state"):
                states = await ledger.day_states(plate, uid, start_day, yesterday, binding_since=track_identity)
            failed = 0
            for day in due_days(start_day, yesterday, states, now, days_per_car):
                try:
                    if track_identities and vin and track_identity == day_bounds(day)[0]:
                        track = await fetch_day(client, uid, day, now=now, not_before=track_identity)
                    else:
                        track = await fetch_day(client, uid, day, now=now)
                    async with _database_stage("save_track", writer):
                        stored = await ledger.save_day(plate, uid, track, checked_at=now, binding_since=track_identity)
                    if stored:
                        stats["stored"] += 1
                        stats["no_data"] += track.state == "no_data"
                except StelsError as exc:
                    stats["errors"] += 1
                    failed += 1
                    if isinstance(exc, StelsHttpError) and exc.status in (401, 429):
                        raise
                    if isinstance(exc, StelsHttpError) and exc.status == 403:
                        break
            restored = recovery.get(plate)
            if restored:
                if (basis == AUTO_IDENTITY_BASIS or not car or not car.vin
                        or not restored.matches(plate, uid, car.code, car.vin)):
                    restored = None
                elif gps_start == now:
                    async with _database_stage("load_binding_recovery"):
                        restored = await after_claim(sessions, restored, gps_start)
            observation = None
            if track_identities and car and vin and basis != AUTO_IDENTITY_BASIS:
                observation = Observation(plate, uid, car.code, vin, now, gps_start, basis)
            first_track = min(gps_start, floors.get((plate, uid), gps_start)) if accepted and gps_start else None
            async with _database_stage("calculate_vehicle"):
                await _refresh(sessions, ledger, plate, uid, history, gps_start, yesterday, now, failed,
                               recovery=restored, observation=observation, first_track=first_track, writer=writer)

    tasks = [asyncio.create_task(one(plate)) for plate in plates]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if save_evidence:
        async with _database_stage("complete_roster"):
            await _finish_roster(sessions, unregistered, now, guard_identity_run=auto is not None)
    return stats
