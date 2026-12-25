"""One immutable identity observation per accepted STELS roster and plate."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import DateTime, String, Text, func, inspect, select
from sqlalchemy.orm import Mapped, mapped_column

from zakaz.storage import Base

OBSERVED_SOURCE = "Непрерывная серия наблюдений реестра СТЕЛС"


class StelsObservation(Base):
    __tablename__ = "mileage_stels_observations"

    plate: Mapped[str] = mapped_column(String(9), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    uid: Mapped[str] = mapped_column(String(128))
    vehicle_code: Mapped[str] = mapped_column(String(100))
    vin: Mapped[str] = mapped_column(String(17))
    binding_since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    basis: Mapped[str] = mapped_column(Text)


@dataclass(frozen=True)
class Observation:
    plate: str
    uid: str
    vehicle_code: str
    vin: str
    checked_at: datetime
    binding_since: datetime
    basis: str

    def matches(self, plate, uid, code, vin):
        from zakaz.oil_store import card_code

        return (self.plate, self.uid, self.vehicle_code, self.vin) == (plate, uid, card_code(code or ""), vin)


def _entry(row):
    from zakaz.mileage_fleet import _utc

    return Observation(row.plate, row.uid, row.vehicle_code, row.vin,
                       _utc(row.checked_at), _utc(row.binding_since), row.basis)


async def has_observations(session):
    connection = await session.connection()
    return await connection.run_sync(lambda conn: inspect(conn).has_table(StelsObservation.__tablename__))


async def last_observations(session) -> dict[str, Observation]:
    if not await has_observations(session):
        return {}
    row = StelsObservation
    latest = select(row.plate, func.max(row.checked_at).label("stamp")).group_by(row.plate).subquery()
    query = select(row).join(latest, (row.plate == latest.c.plate) & (row.checked_at == latest.c.stamp))
    return {entry.plate: _entry(entry) for entry in await session.scalars(query)}


async def record_observation(session, entry: Observation):
    """The caller holds the binding lock. A replay may not rewrite a prior observation."""
    previous = await session.get(StelsObservation, (entry.plate, entry.checked_at))
    if previous is not None:
        if _entry(previous) != entry:
            raise ValueError("Разные привязки СТЕЛС на одно и то же время")
        return
    session.add(StelsObservation(**vars(entry)))


async def seed_observations(session, approved, through):
    from zakaz.mileage_fleet import StelsBindingPeriod, _utc
    from zakaz.oil_store import card_code

    if not await has_observations(session):
        raise ValueError("Не установлена миграция наблюдений СТЕЛС")
    periods = {p.plate: p for p in await session.scalars(
        select(StelsBindingPeriod).where(StelsBindingPeriod.valid_to.is_(None))
    )}
    for proof in approved:
        p = periods[proof.plate]
        if (p.uid, card_code(p.vehicle_code)) != (proof.uid, proof.vehicle_code):
            raise ValueError("Во время принятия архива изменилась машина")
        existing = await session.get(StelsObservation, (proof.plate, through))
        basis = existing.basis if existing else p.basis
        await record_observation(session, Observation(
            proof.plate, p.uid, proof.vehicle_code, proof.vin, through, _utc(p.valid_from), basis,
        ))


def consecutive(previous: datetime, current: datetime) -> bool:
    """Compare Moscow schedule slots (02:15, 08:15, 14:15, 20:15), not exact launch seconds."""
    from zakaz.telematics_schedule import MOSCOW

    if previous.utcoffset() is None or current.utcoffset() is None or current < previous:
        return False
    epoch = datetime(1970, 1, 1, 2, 15, tzinfo=MOSCOW)
    interval = timedelta(hours=6)
    return (current.astimezone(MOSCOW) - epoch) // interval - (previous.astimezone(MOSCOW) - epoch) // interval <= 1


def observed_proof(period, observation: Observation | None, card, checked: datetime):
    """Verify today's method at today's observation, never move the original GPS storage key."""
    from zakaz.mileage_fleet import AUTO_IDENTITY_BASIS, AUTOMATIC_BASES, StelsBindingPeriod, _utc

    if observation is None or period.valid_to is not None or period.basis not in AUTOMATIC_BASES:
        return period
    if observation.binding_since != _utc(period.valid_from):
        return period if observation.checked_at < _utc(period.valid_from) else None
    if (observation.checked_at != _utc(checked) or not card
            or not observation.matches(period.plate, period.uid, period.vehicle_code, card.vin)
            or observation.basis not in AUTOMATIC_BASES or observation.basis == AUTO_IDENTITY_BASIS):
        return None
    return StelsBindingPeriod(plate=period.plate, uid=period.uid, vehicle_code=period.vehicle_code,
                              valid_from=observation.checked_at, basis=observation.basis)


async def close_observed_period(session, period, *, now: datetime) -> None:
    """Keep the proved section before a pause. Never fill the pause itself."""
    from zakaz.mileage_fleet import AUTO_IDENTITY_BASIS, AUTOMATIC_BASES, _utc
    from zakaz.oil_store import card_code
    from zakaz.stels_assignment import StelsAssignment

    if (period.valid_to is None or period.basis not in AUTOMATIC_BASES
            or period.basis == AUTO_IDENTITY_BASIS or not await has_observations(session)):
        return
    row = StelsObservation
    observations = list(await session.scalars(select(row).where(
        row.plate == period.plate, row.binding_since == period.valid_from,
        row.checked_at >= period.valid_from, row.checked_at <= period.valid_to,
    ).order_by(row.checked_at)))
    if len(observations) < 2:
        return
    first, last = _entry(observations[0]), _entry(observations[-1])
    if (last.checked_at != _utc(period.valid_to) or last.checked_at > now
            or not first.matches(period.plate, period.uid, period.vehicle_code, last.vin)):
        return
    for earlier, later in zip(observations, observations[1:]):
        if (not first.matches(later.plate, later.uid, later.vehicle_code, later.vin)
                or not consecutive(_utc(earlier.checked_at), _utc(later.checked_at))):
            return
    # Closing is serialized with claims, transfers and revocations. Do not
    # resurrect a withdrawn observation if the transition is replayed.
    key = dict(plate=period.plate, uid=period.uid, vehicle_code=card_code(period.vehicle_code),
               vin=first.vin, start=first.checked_at, end=last.checked_at, source=OBSERVED_SOURCE)
    if await session.scalar(select(StelsAssignment.id).filter_by(**key)) is None:
        session.add(StelsAssignment(**key, recorded_at=now))
