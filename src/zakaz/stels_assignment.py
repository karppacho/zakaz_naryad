"""Bounded STELS history grants, kept separately from original tracker periods.

Manual installation documents, a one-time operator decision and completed
observation chains have distinct sources. None is an odometer reading.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, String, Text, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, aliased, mapped_column

from zakaz.storage import Base

if TYPE_CHECKING:
    from zakaz.active_fleet import ActiveFleet
    from zakaz.mileage_fleet import (
        MileageVehicle,
        StelsBindingEvidence,
        StelsBindingPeriod,
        StelsIdentityCache,
        StelsRosterRun,
    )
    from zakaz.stels_observation import Observation


@dataclass(frozen=True)
class Assignment:
    plate: str
    uid: str
    vehicle_code: str
    vin: str
    start: datetime
    end: datetime
    source: str


class StelsAssignment(Base):
    __tablename__ = "mileage_stels_assignments"
    __table_args__ = (
        CheckConstraint("start < \"end\"", name="ck_stels_assignment_interval"),
        CheckConstraint("recorded_at >= \"end\"", name="ck_stels_assignment_recorded"),
        CheckConstraint("revoked_at >= recorded_at", name="ck_stels_assignment_revoked"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    plate: Mapped[str] = mapped_column(String(9))
    uid: Mapped[str] = mapped_column(String(128))
    vehicle_code: Mapped[str] = mapped_column(String(100))
    vin: Mapped[str] = mapped_column(String(17))
    start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def _normalize(assignment: Assignment, now: datetime) -> Assignment:
    from zakaz.mileage_fleet import AUTOMATIC_BASES
    from zakaz.oil_store import card_code
    from zakaz.one_c_search import validated_plate
    from zakaz.order_vin import normalize_order_vin

    plate, uid, code, vin, source = (
        assignment.plate, assignment.uid, assignment.vehicle_code, assignment.vin, assignment.source,
    )
    if not all(isinstance(value, str) for value in (plate, uid, code, vin, source)):
        raise ValueError("Нужны госномер, UID трекера, код машины, полный VIN и источник установки.")
    code, vin, source = card_code(code), normalize_order_vin(vin), source.strip()
    if (not plate or validated_plate(plate) != plate or not uid or uid.strip() != uid
            or len(uid) > 128 or not code or len(code) > 100 or not vin
            or not source or source in AUTOMATIC_BASES):
        raise ValueError("Нужны госномер, UID трекера, код машины, полный VIN и источник установки.")
    start, end = assignment.start, assignment.end
    if not all(isinstance(tick, datetime) and tick.utcoffset() is not None
               for tick in (start, end, now)):
        raise ValueError("Для границ подтверждения и времени проверки нужен часовой пояс.")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if not start < end <= now.astimezone(UTC):
        raise ValueError("Интервал установки должен иметь ненулевую длительность и закончиться к проверке.")
    return replace(assignment, vehicle_code=code, vin=vin, start=start, end=end, source=source)


def matches_assignment(assignment: Assignment, plate: str, uid: str, vehicle_code: str, vin: str) -> bool:
    """Compare the full identity; a missing or visually similar VIN never qualifies."""
    from zakaz.oil_store import card_code
    from zakaz.order_vin import normalize_order_vin

    full_vin = normalize_order_vin(vin)
    return bool(full_vin and full_vin == normalize_order_vin(assignment.vin)
                and assignment.plate == plate and assignment.uid == uid
                and card_code(assignment.vehicle_code) == card_code(vehicle_code or ""))


async def _has_table(session: AsyncSession) -> bool:
    connection = await session.connection()
    return await connection.run_sync(lambda conn: inspect(conn).has_table(StelsAssignment.__tablename__))


def _to_assignment(row: StelsAssignment) -> Assignment:
    from zakaz.mileage_fleet import _utc

    return Assignment(row.plate, row.uid, row.vehicle_code, row.vin,
                      _utc(row.start), _utc(row.end), row.source)


async def _active_rows(session: AsyncSession, *, plate: str | None = None) -> list[StelsAssignment]:
    if not await _has_table(session):
        return []
    query = select(StelsAssignment).where(StelsAssignment.revoked_at.is_(None))
    if plate is not None:
        query = query.where(StelsAssignment.plate == plate)
    return list(await session.scalars(query.order_by(
        StelsAssignment.plate, StelsAssignment.id,
    )))


async def load_assignments(session: AsyncSession, *, plate: str | None = None) -> list[Assignment]:
    """Read active evidence without changing an older database or returning audit-only rows."""
    return [_to_assignment(row) for row in await _active_rows(session, plate=plate)]


async def _exact_row(session: AsyncSession, assignment: Assignment) -> StelsAssignment | None:
    query = select(StelsAssignment).where(
        StelsAssignment.plate == assignment.plate, StelsAssignment.uid == assignment.uid,
        StelsAssignment.vehicle_code == assignment.vehicle_code, StelsAssignment.vin == assignment.vin,
        StelsAssignment.start == assignment.start, StelsAssignment.end == assignment.end,
        StelsAssignment.source == assignment.source,
    )
    return (await session.scalars(query)).one_or_none()


@dataclass(frozen=True)
class _ValidationSnapshot:
    active: ActiveFleet
    roster: StelsRosterRun
    vehicles: dict[str, tuple[MileageVehicle, StelsBindingEvidence | None]]
    uid_claims: Counter[str]
    code_claims: Counter[str]
    identities: dict[tuple[str, str, str], list[StelsIdentityCache]]
    periods: list[StelsBindingPeriod]
    proofs: list[Assignment]
    observations: dict[str, Observation]


async def _load_validation_snapshot(
    session: AsyncSession, now: datetime, proofs: list[Assignment],
) -> _ValidationSnapshot:
    from zakaz.active_fleet import load_active_fleet
    from zakaz.mileage_fleet import (
        MileageVehicle,
        StelsBindingEvidence,
        StelsBindingPeriod,
        StelsRosterRun,
        _utc,
        has_stels_binding_evidence,
        has_stels_track_history,
    )
    from zakaz.oil_store import card_code
    from zakaz.stels_binding_trust import binding_identities
    from zakaz.stels_identity_cache import load_stels_identity_run
    from zakaz.stels_observation import last_observations

    if not await has_stels_binding_evidence(session) or not await has_stels_track_history(session):
        raise ValueError("Нет подтверждённого текущего списка СТЕЛС и истории привязок.")
    roster = await session.get(StelsRosterRun, 1)
    if roster is None:
        raise ValueError("Нет подтверждённого текущего списка СТЕЛС.")
    identity_run = await load_stels_identity_run(session)
    if identity_run is not None and _utc(identity_run.checked_at) > _utc(roster.checked_at):
        raise ValueError("Суточная проверка привязок СТЕЛС ещё не завершена.")
    active = await load_active_fleet(session, suffix_at=now)
    rows = (await session.execute(select(MileageVehicle, StelsBindingEvidence).outerjoin(StelsBindingEvidence))).all()
    return _ValidationSnapshot(
        active=active,
        roster=roster,
        vehicles={vehicle.plate: (vehicle, evidence) for vehicle, evidence in rows},
        uid_claims=Counter(vehicle.uid for vehicle, _ in rows if vehicle.uid),
        code_claims=Counter(card_code(vehicle.vehicle_code) for vehicle, _ in rows if vehicle.vehicle_code),
        identities=await binding_identities(session),
        periods=list(await session.scalars(select(StelsBindingPeriod))),
        proofs=proofs,
        observations=await last_observations(session),
    )


def _check_record_timestamp(row: StelsAssignment, now: datetime) -> None:
    from zakaz.mileage_fleet import _utc

    if row.revoked_at is not None:
        raise ValueError("Подтверждение установки СТЕЛС отозвано.")
    if _utc(row.recorded_at) > now:
        raise ValueError("Подтверждение установки появилось позже времени проверки.")


def _validate_against_snapshot(assignment: Assignment, snapshot: _ValidationSnapshot, now: datetime) -> None:
    from zakaz.mileage_fleet import ROSTER_BASIS, _utc, current_gps_start
    from zakaz.oil_store import card_code
    from zakaz.order_vin import normalize_order_vin
    from zakaz.stels_binding_trust import binding_identity_issue, gps_period_has_proof
    from zakaz.stels_observation import observed_proof

    plate, uid, code, vin = assignment.plate, assignment.uid, assignment.vehicle_code, assignment.vin
    card = snapshot.active.unique(plate)
    if (card is None or card.code != code or card.vin != vin
            or any(other.plate != plate and other.code == code
                   for cards in snapshot.active.cards.values() for other in cards)):
        raise ValueError("Текущая карточка 1С не подтверждает уникальное совпадение госномера, кода и VIN.")

    vehicle, evidence = snapshot.vehicles.get(plate, (None, None))
    start = current_gps_start(vehicle, evidence, snapshot.roster, now)
    if (start is None or vehicle.uid != uid or card_code(vehicle.vehicle_code) != code
            or uid in snapshot.roster.unregistered_uids
            or snapshot.uid_claims[uid] != 1 or snapshot.code_claims[code] != 1):
        raise ValueError("Текущая привязка трекера отсутствует, просрочена или спорна.")

    matches = snapshot.identities.get((plate, uid, code), ())
    periods = []
    current = None
    for period in snapshot.periods:
        period_code = card_code(period.vehicle_code)
        key = (period.plate, period.uid, period_code)
        other_records = snapshot.identities.get(key, ())
        if (plate != period.plate and uid != period.uid and code != period_code
                and not any(normalize_order_vin(row.vin) == vin for row in other_records)):
            continue
        period_start = _utc(period.valid_from)
        period_end = _utc(period.valid_to) if period.valid_to is not None else None
        same_owner = key == (plate, uid, code)
        if same_owner and period_end is None and period_start == start:
            current = period
        periods.append((period, period_start, period_end, same_owner))

    if current is None:
        raise ValueError("Текущий период не подтверждает привязку трекера.")
    proof_period = observed_proof(current, snapshot.observations.get(plate), card, vehicle.checked_at)
    if proof_period is None:
        raise ValueError("Последняя проверка СТЕЛС не подтверждает текущую машину.")
    period_has_proof = gps_period_has_proof(proof_period, matches)
    # A cached VIN lookup can stop because the roster now supplies a direct
    # plate. The shared proof guard checks the pause reason and switch time.
    if any(row.paused_at is not None for row in matches) and (
        proof_period.basis.strip() != ROSTER_BASIS or not period_has_proof
    ):
        raise ValueError("Текущая привязка трекера приостановлена.")
    if not period_has_proof or binding_identity_issue(
        proof_period, matches, card, snapshot.active, _utc(vehicle.checked_at), now,
    ):
        raise ValueError("Текущий период не подтверждает привязку трекера.")
    for period, period_start, period_end, same_owner in periods:
        if period_end is not None and period_end <= period_start:
            continue
        if period is not current and (period_end is None or period_end > max(start, period_start)):
            raise ValueError("Текущая привязка пересекается с другим периодом.")
        if (not same_owner and period_start < assignment.end
                and (period_end is None or period_end > assignment.start)):
            raise ValueError("Подтверждение пересекается с периодом другого владельца.")

    for other in snapshot.proofs:
        if (other.start >= assignment.end or other.end <= assignment.start
                or matches_assignment(other, plate, uid, code, vin)):
            continue
        if (other.plate == plate or other.uid == uid or card_code(other.vehicle_code) == code
                or normalize_order_vin(other.vin) == vin):
            raise ValueError("Подтверждение пересекается с документом другого владельца.")


async def validate_assignment(session: AsyncSession, assignment: Assignment, *, now: datetime) -> None:
    """Recheck a proof against current ownership, pauses and competing history."""
    assignment = _normalize(assignment, now)
    now = now.astimezone(UTC)
    if not await _has_table(session):
        raise ValueError("Не установлена миграция подтверждений установки СТЕЛС.")
    recorded = await _exact_row(session, assignment)
    if recorded is not None:
        _check_record_timestamp(recorded, now)
    snapshot = await _load_validation_snapshot(session, now, await load_assignments(session))
    _validate_against_snapshot(assignment, snapshot, now)


async def validated_assignments(
    session: AsyncSession, *, now: datetime, plate: str | None = None,
) -> list[Assignment]:
    """Read verified proofs with one shared snapshot; the plate only filters results."""
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("Для времени проверки нужен часовой пояс.")
    now = now.astimezone(UTC)
    rows = [(row, _to_assignment(row)) for row in await _active_rows(session)]
    candidates = [(row, proof) for row, proof in rows if plate is None or proof.plate == plate]
    if not candidates:
        return []
    try:
        snapshot = await _load_validation_snapshot(session, now, [proof for _, proof in rows])
    except ValueError:
        return []
    validated = []
    for row, proof in candidates:
        try:
            _check_record_timestamp(row, now)
            proof = _normalize(proof, now)
            _validate_against_snapshot(proof, snapshot, now)
        except ValueError:
            continue
        validated.append(proof)
    return validated


async def record_assignment(sessions: async_sessionmaker[AsyncSession], assignment: Assignment,
                            *, now: datetime) -> bool:
    """Save new evidence atomically; an exact retry never revives a revoked record."""
    from zakaz.mileage_daily import _lock_bindings
    from zakaz.stels_baseline import BASELINE_SOURCE
    from zakaz.stels_observation import OBSERVED_SOURCE

    assignment = _normalize(assignment, now)
    if assignment.source in (BASELINE_SOURCE, OBSERVED_SOURCE):
        raise ValueError("Системное основание нельзя указывать вместо акта установки")
    async with sessions.begin() as session:
        await _lock_bindings(session)
        if not await _has_table(session):
            raise ValueError("Не установлена миграция подтверждений установки СТЕЛС.")
        if await _exact_row(session, assignment) is not None:
            return False
        await validate_assignment(session, assignment, now=now)
        session.add(StelsAssignment(
            plate=assignment.plate, uid=assignment.uid, vehicle_code=assignment.vehicle_code, vin=assignment.vin,
            start=assignment.start, end=assignment.end, source=assignment.source, recorded_at=now.astimezone(UTC),
        ))
        return True


async def _invalidate_projections(session: AsyncSession, assignment: Assignment, recorded_at: datetime) -> None:
    from zakaz.mileage_day import day_bounds
    from zakaz.mileage_fleet import (
        MileageComparison,
        MileageVehicle,
        StelsBindingEvidence,
        StelsBindingPeriod,
        _utc,
    )
    from zakaz.mileage_ledger import MileageReadingRow
    from zakaz.oil_store import card_code

    vehicle = await session.get(MileageVehicle, assignment.plate, with_for_update=True)
    if (vehicle is None or vehicle.uid != assignment.uid
            or card_code(vehicle.vehicle_code or "") != assignment.vehicle_code
            or _utc(vehicle.checked_at) < recorded_at):
        return

    evidence = await session.get(StelsBindingEvidence, assignment.plate)
    if evidence is not None and evidence.verified_since is not None and evidence.verified_at is not None:
        binding_start, calculated_at = _utc(evidence.verified_since), _utc(evidence.verified_at)
    else:
        # A new claim or pause can clear the roster evidence before replacing the
        # cached estimate. The last matching closed period still bounds that cache.
        query = select(StelsBindingPeriod).where(
            StelsBindingPeriod.plate == assignment.plate, StelsBindingPeriod.uid == assignment.uid,
            StelsBindingPeriod.valid_to.is_not(None), StelsBindingPeriod.valid_to <= vehicle.checked_at,
        ).order_by(StelsBindingPeriod.valid_to.desc(), StelsBindingPeriod.valid_from.desc())
        last = next((period for period in await session.scalars(query)
                     if card_code(period.vehicle_code) == assignment.vehicle_code), None)
        if last is None:
            return
        binding_start, calculated_at = _utc(last.valid_from), _utc(last.valid_to)

    start, end = assignment.start, min(assignment.end, binding_start)
    if start >= end or calculated_at < recorded_at:
        return

    if vehicle.reading_at is not None and vehicle.through is not None:
        measured = _utc(vehicle.reading_at)
        # Match the odometer history rule: a date-only value starts on the next day.
        anchor = measured + timedelta(days=1) if vehicle.day_only else measured
        cutoff = day_bounds(vehicle.through)[1]
        if max(anchor, start) < min(cutoff, end):
            vehicle.gps_km = None
            vehicle.as_of = vehicle.reading_at
            vehicle.missing_days = vehicle.partial_days = 0
            if vehicle.status == "tracked":
                vehicle.status = "partial"

    first, last = aliased(MileageReadingRow), aliased(MileageReadingRow)
    pairs = await session.execute(
        select(MileageComparison, first.gps_from, last.gps_from)
        .outerjoin(first, (first.plate == MileageComparison.plate) & (first.event_id == MileageComparison.start_id))
        .outerjoin(last, (last.plate == MileageComparison.plate) & (last.event_id == MileageComparison.end_id))
        .where(MileageComparison.plate == assignment.plate, MileageComparison.active.is_(True))
    )
    for pair, first_at, last_at in pairs:
        right = _utc(last_at) if last_at is not None else _utc(pair.measured_at)
        if last_at is None and pair.day_only:
            right += timedelta(days=1)
        # Without the original start reading, retain a comparison only if even
        # its known end rules out use of this proof.
        left = _utc(first_at) if first_at is not None else start
        if max(left, start) < min(right, end):
            pair.active = False


async def revoke_assignment(sessions: async_sessionmaker[AsyncSession], assignment: Assignment,
                            *, now: datetime) -> bool:
    """Remove a proof from calculation, preserving its original data and revoke time."""
    from zakaz.mileage_daily import _lock_bindings
    from zakaz.mileage_fleet import _utc

    assignment = _normalize(assignment, now)
    now = now.astimezone(UTC)
    async with sessions.begin() as session:
        await _lock_bindings(session)
        row = await _exact_row(session, assignment) if await _has_table(session) else None
        if row is None or row.revoked_at is not None:
            return False
        if now < _utc(row.recorded_at):
            raise ValueError("Время отзыва не может предшествовать записи подтверждения.")
        await _invalidate_projections(session, assignment, _utc(row.recorded_at))
        row.revoked_at = now
        return True
