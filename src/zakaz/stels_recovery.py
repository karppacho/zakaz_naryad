"""History grants authorize time, not kilometres. Raw period keys never move."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from zakaz.mileage_fleet import StelsBindingPeriod, _utc
from zakaz.mileage_ledger import MileageLedger, MileageSpan, TrackWindow
from zakaz.oil_store import card_code
from zakaz.stels_assignment import (
    Assignment,
    StelsAssignment,
    _to_assignment,
    matches_assignment,
    validated_assignments,
)
from zakaz.stels_baseline import BASELINE_SOURCE
from zakaz.stels_observation import OBSERVED_SOURCE


@dataclass(frozen=True)
class Recovery:
    proofs: tuple[Assignment, ...]
    windows: tuple[TrackWindow, ...]

    @property
    def proof(self):
        return self.proofs[0]

    def matches(self, plate, uid, code, vin):
        return matches_assignment(self.proof, plate, uid, code, vin)

    def prior(self, current: datetime) -> tuple[TrackWindow, ...]:
        """Never authorize any part of the current open period retroactively."""
        accepted = [p for p in self.proofs if p.source == BASELINE_SOURCE]
        result = []
        for window in self.windows:
            if window.start >= current:
                continue
            end = min(window.end, current)
            cuts = sorted({window.start, end} | {t for p in accepted for t in (p.start, p.end)
                                                 if window.start < t < end})
            for left, right in zip(cuts, cuts[1:]):
                legacy = any(p.start <= left and right <= p.end for p in accepted)
                result.append(TrackWindow(left, right, window.binding_since, strict_start=True,
                                          strict_end=True, accepted_history=legacy))
        return tuple(result)


def _windows(proofs, periods):
    # Resolve each interval in registration order. A later overlapping act
    # may extend coverage but must not change the key of a saved version.
    saved = [(_utc(p.valid_from), _utc(p.valid_to)) for p in periods if p.valid_to is not None]
    cuts = {t for proof in proofs for t in (proof.start, proof.end)}
    cuts.update(t for pair in saved for t in pair)
    ordered = sorted(cuts)
    result = []
    for left, right in zip(ordered, ordered[1:]):
        proof = next((p for p in proofs if p.start <= left and p.end >= right), None)
        if proof is None:
            continue
        owners = [start for start, end in saved if start <= left and end >= right]
        if len(owners) > 1:
            return ()  # two original versions claim the same time
        if owners:
            key = owners[0]
        else:
            # Previously unobserved time gets a separate key, never a backdated binding.
            key = max([proof.start, *(end for start, end in saved if start < end <= left)])
        if result and result[-1].end == left and result[-1].binding_since == key:
            left = result.pop().start
        result.append(TrackWindow(left, right, key))
    return tuple(result)


async def after_claim(sessions, recovery: Recovery, current: datetime) -> Recovery | None:
    # _claim may just have closed the period whose tracks the new evidence covers.
    p = recovery.proof
    async with sessions() as session:
        periods = await session.scalars(select(StelsBindingPeriod).where(
            StelsBindingPeriod.plate == p.plate, StelsBindingPeriod.uid == p.uid,
            StelsBindingPeriod.valid_to.is_not(None), StelsBindingPeriod.valid_from < current,
        ).order_by(StelsBindingPeriod.valid_from))
        # The just-closed series was saved inside _claim, after the last
        # complete roster was validated. Only that same identity is eligible.
        recent = await session.scalars(select(StelsAssignment).where(
            StelsAssignment.plate == p.plate, StelsAssignment.uid == p.uid,
            StelsAssignment.vehicle_code == p.vehicle_code, StelsAssignment.vin == p.vin,
            StelsAssignment.source == OBSERVED_SOURCE, StelsAssignment.recorded_at == current,
            StelsAssignment.end <= current, StelsAssignment.revoked_at.is_(None),
        ))
        observed = tuple(_to_assignment(row) for row in recent)
        proofs = recovery.proofs + observed
        windows = _windows(proofs, [r for r in periods if card_code(r.vehicle_code) == p.vehicle_code])
    return Recovery(proofs, windows) if windows else None


async def load_recovery(sessions, now: datetime, *, plate: str | None = None) -> dict[str, Recovery]:
    """Fail closed for disputed records; databases predating the migration still work."""
    async with sessions() as session:
        approved = defaultdict(list)
        for proof in await validated_assignments(session, now=now, plate=plate):
            approved[proof.plate].append(proof)
        if not approved:
            return {}
        by_car = defaultdict(list)
        query = select(StelsBindingPeriod).where(
            StelsBindingPeriod.plate.in_(approved), StelsBindingPeriod.valid_to.is_not(None),
        ).order_by(StelsBindingPeriod.valid_from)
        for period in await session.scalars(query):
            p = approved[period.plate][0]
            if period.uid == p.uid and card_code(period.vehicle_code) == card_code(p.vehicle_code):
                by_car[period.plate].append(period)
        result = {}
        for key, proofs in approved.items():
            first = proofs[0]
            if not all(matches_assignment(p, key, first.uid, first.vehicle_code, first.vin) for p in proofs):
                continue
            windows = _windows(proofs, by_car[key])
            if windows:
                result[key] = Recovery(tuple(proofs), windows)
        return result


async def measured_path(
    ledger: MileageLedger, plate: str, uid: str, start: datetime, end: datetime,
    current: datetime, *, recovery: Recovery | None, horizon: datetime,
) -> MileageSpan:
    """Keep actual installation boundaries when clipping by an odometer in mid-day."""
    history = ()
    if recovery and (recovery.proof.plate, recovery.proof.uid) == (plate, uid):
        history = recovery.prior(current)
    windows = list(history)
    if current < horizon:
        windows.append(TrackWindow(current, horizon, current))
    return await ledger.distance_windows(plate, uid, start, end, windows)
