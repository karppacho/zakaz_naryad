"""Accept the accumulated STELS archive once, without recording an installation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.mileage_fleet import ROSTER_MAX_AGE, _utc
from zakaz.oil_store import card_code
from zakaz.order_vin import normalize_order_vin
from zakaz.stels_assignment import (
    Assignment,
    StelsAssignment,
    _has_table,
    _load_validation_snapshot,
    _normalize,
    _to_assignment,
    _validate_against_snapshot,
    _ValidationSnapshot,
    load_assignments,
    matches_assignment,
)
from zakaz.storage import ServiceMeta

BASELINE_KEY = "stels.archive_accepted_through"
BASELINE_SOURCE = "Решение пользователя: накопленная история СТЕЛС принята без перепривязок"
# Technical floor for the archive, not evidence that a tracker was installed then.
_ARCHIVE_START = datetime(1970, 1, 1, tzinfo=UTC)


def _shares_key(assignment: Assignment, other: Assignment) -> bool:
    return (assignment.plate == other.plate or assignment.uid == other.uid
            or assignment.vehicle_code == card_code(other.vehicle_code)
            or assignment.vin == normalize_order_vin(other.vin))


def _archive_start(assignment: Assignment, snapshot: _ValidationSnapshot) -> datetime:
    """After a known transfer, start no earlier than the first safe observation."""
    plate, uid, code, vin = assignment.plate, assignment.uid, assignment.vehicle_code, assignment.vin
    own_starts = []
    boundary = _ARCHIVE_START
    for period in snapshot.periods:
        key = period.plate, period.uid, card_code(period.vehicle_code)
        if key == (plate, uid, code):
            own_starts.append(_utc(period.valid_from))
            continue
        if (plate == key[0] or uid == key[1] or code == key[2]
                or any(normalize_order_vin(row.vin) == vin for row in snapshot.identities.get(key, ()))):
            # An open competing period or a transfer after the cut has no safe archive.
            if period.valid_to is None:
                return assignment.end
            boundary = max(boundary, _utc(period.valid_from), _utc(period.valid_to))

    for other in snapshot.proofs:
        if _shares_key(assignment, other) and not matches_assignment(other, plate, uid, code, vin):
            boundary = max(boundary, other.end)

    if boundary > _ARCHIVE_START:
        return min((start for start in own_starts if start >= boundary), default=assignment.end)
    return _ARCHIVE_START


async def accept_history(
    sessions: async_sessionmaker[AsyncSession], *, through: datetime, now: datetime,
) -> dict[str, int]:
    """Approve a fixed completed roster; commit the batch and the marker together."""
    from zakaz.mileage_daily import _lock_bindings
    from zakaz.stels_observation import seed_observations

    if not isinstance(through, datetime) or through.utcoffset() != timedelta(0):
        raise ValueError("Для границы принятой истории СТЕЛС нужно время UTC.")
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("Для времени проверки нужен часовой пояс.")
    through, now = through.astimezone(UTC), now.astimezone(UTC)
    if through > now:
        raise ValueError("Принятая история СТЕЛС не может заканчиваться в будущем.")

    async with sessions.begin() as session:
        await _lock_bindings(session)
        if await session.get(ServiceMeta, BASELINE_KEY) is not None:
            return {"accepted": 0, "skipped": 0, "already_applied": 1}
        if not await _has_table(session):
            raise ValueError("Не установлена миграция подтверждений установки СТЕЛС.")
        snapshot = await _load_validation_snapshot(session, now, await load_assignments(session))
        if _utc(snapshot.roster.checked_at) != through or now - through > ROSTER_MAX_AGE:
            raise ValueError("Граница истории должна совпадать со свежей завершённой проверкой СТЕЛС.")
        withdrawn = [_to_assignment(row) for row in await session.scalars(
            select(StelsAssignment).where(StelsAssignment.revoked_at.is_not(None)),
        )]

        approved = []
        for plate, (vehicle, _) in snapshot.vehicles.items():
            car = snapshot.active.unique(plate)
            if car is None or not car.vin or not vehicle.uid:
                continue
            candidate = Assignment(plate, vehicle.uid, car.code, car.vin, _ARCHIVE_START, through, BASELINE_SOURCE)
            try:
                candidate = _normalize(candidate, now)
                candidate = replace(candidate, start=_archive_start(candidate, snapshot))
                # The blanket decision does not replace an explicitly withdrawn proof.
                if candidate.start >= through or any(
                    old.start < through and old.end > candidate.start and _shares_key(candidate, old)
                    for old in withdrawn
                ):
                    continue
                _validate_against_snapshot(candidate, snapshot, now)
            except ValueError:
                continue
            approved.append(candidate)

        result = {"accepted": len(approved), "skipped": len(snapshot.vehicles) - len(approved), "already_applied": 0}
        if not approved:
            return result
        session.add_all(StelsAssignment(
            plate=p.plate, uid=p.uid, vehicle_code=p.vehicle_code, vin=p.vin,
            start=p.start, end=p.end, source=p.source, recorded_at=now,
        ) for p in approved)
        session.add(ServiceMeta(key=BASELINE_KEY, value=through.isoformat()))
        await seed_observations(session, approved, through)
        return result
