"""Bounded, opt-in backfill. The scheduled collector never starts a historical download."""
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from zakaz.fleet_store import HistoryStore
from zakaz.maintenance_monitor import match_objects, verified_object_bindings
from zakaz.maintenance_source import load_mileage_readings
from zakaz.mileage_day import DayTrack, day_bounds, fetch_day
from zakaz.mileage_fleet import ROSTER_MAX_AGE, StelsBindingEvidence, _utc
from zakaz.mileage_ledger import MileageLedger, TrackWindow, _track_runs
from zakaz.stels import StelsClient
from zakaz.stels_assignment import Assignment, validated_assignments
from zakaz.stels_identity import build_identity_profiles
from zakaz.stels_recovery import load_recovery
from zakaz.storage import ServiceMeta
from zakaz.telematics_schedule import MOSCOW

_DAY = timedelta(days=1)
_TICK = timedelta(microseconds=1)


@dataclass(frozen=True)
class _BoundedArchive:
    """Do not request the usual two hours of context outside authorized time."""
    client: StelsClient
    start: datetime
    end: datetime
    authorize: Callable[[], Awaitable[None]]

    async def positions(self, uid, start, end):
        start = max(start, self.start)
        # STELS takes inclusive integer milliseconds; never round the beginning
        # down into unproved time or request the end of a half-open interval.
        start += timedelta(microseconds=-start.microsecond % 1000)
        end = min(end, self.end - _TICK)
        if start >= end:
            return []
        await self.authorize()
        return await self.client.positions(uid, start, end)


async def _check_registry(client, proof: Assignment):
    objects = await client.list_objects()
    profile = build_identity_profiles(objects).get(proof.uid)
    direct = match_objects(objects)
    if (profile is None or sum(o.uid == proof.uid for o in objects) != 1
            or not profile.vin_agrees(proof.vin) or profile.vin_claimed_by_other(proof.vin)
            or not ((direct.get(proof.plate) == proof.uid
                     and proof.plate in verified_object_bindings(objects, direct))
                    or profile.candidate_plate == proof.plate)):
        raise ValueError("Текущий реестр СТЕЛС не подтверждает прежнее назначение трекера")
    return profile.fingerprint


@dataclass(frozen=True)
class _ArchiveDay:
    binding_since: datetime
    day: date
    contexts: tuple[tuple[datetime, datetime], ...]
    checked_at: datetime | None


async def _pending_days(
    ledger: MileageLedger, plate: str, uid: str, base: datetime, cutoff: datetime,
    windows: Sequence[TrackWindow], now: datetime,
) -> list[_ArchiveDay]:
    if not windows or base >= cutoff:
        return []
    span = await ledger.distance_windows(plate, uid, base, cutoff, windows)
    gap_ends = [end for _, end in span.gaps]
    first_day_start = day_bounds(base.astimezone(MOSCOW).date())[0]
    contexts = defaultdict(set)
    incomplete = defaultdict(set)
    for run in _track_runs(windows):
        context = (run[0].start, run[-1].end)
        for window in run:
            left, right = max(window.start, first_day_start), min(window.end, cutoff)
            if left >= right:
                continue
            first = left.astimezone(MOSCOW).date()
            last = (right - _TICK).astimezone(MOSCOW).date()
            for offset in range((last - first).days + 1):
                day = first + offset * _DAY
                day_start, day_end = day_bounds(day)
                # Retain other proved pieces of this day's version even when
                # an updated odometer no longer needs those earlier pieces.
                contexts[window.binding_since, day].add(context)
                needed_start, needed_end = max(left, day_start, base), min(right, day_end)
                index = bisect_right(gap_ends, needed_start)
                if needed_start < needed_end and index < len(span.gaps) and span.gaps[index][0] < needed_end:
                    incomplete[window.binding_since].add(day)

    attempts = []
    for key, days in incomplete.items():
        states = await ledger.day_states(plate, uid, min(days), max(days), binding_since=key)
        for day in days:
            state = states.get(day)
            if state and (state.status == "track_review" or now - state.checked_at < _DAY):
                continue
            attempts.append(_ArchiveDay(key, day, tuple(sorted(contexts[key, day])), state.checked_at if state else None))
    # Prefer untouched days; then revisit the least recently attempted ones,
    # even when every retry of the latest day still downloads a partial track.
    return sorted(attempts, key=lambda a: (a.checked_at is not None, a.checked_at or now,
                                           -a.day.toordinal(), a.binding_since))


async def _collect_day(
    attempt: _ArchiveDay, client: StelsClient, uid: str, now: datetime, authorize: Callable[[], Awaitable[None]],
) -> DayTrack:
    tracks = [
        await fetch_day(_BoundedArchive(client, start, end, authorize), uid, attempt.day, now=now)
        for start, end in attempt.contexts
    ]
    if len(tracks) == 1:
        return tracks[0]
    # One saved whole version per key/day; never connect points across pauses.
    observed = [track for track in tracks if track.first_at is not None]
    return DayTrack(
        attempt.day, tuple(part for track in tracks for part in track.segments),
        sum(track.fixes for track in tracks),
        observed[0].first_at if observed else None, observed[-1].last_at if observed else None,
        "partial" if observed else "no_data",
    )


async def backfill(sessions, client: StelsClient, plate: str, *, now: datetime, budget: int) -> int:
    if now.utcoffset() is None or not 1 <= budget <= 31:
        raise ValueError("Нужны время с часовым поясом и лимит 1–31 машино-суток")
    store = HistoryStore(sessions)
    register = await store.register_time(require_complete=True)
    if register is None or register.utcoffset() is None or not now - ROSTER_MAX_AGE <= register <= now:
        raise ValueError("Для восстановления нужен свежий полный журнал 1С")
    recovery = (await load_recovery(sessions, now, plate=plate)).get(plate)
    if not recovery:
        return 0
    proof = recovery.proof
    history = (await load_mileage_readings(sessions, now=now, vehicle_codes={plate: proof.vehicle_code})).get(plate)
    if not history or history.review or not history.readings or not history.readings[-1].vehicle_verified:
        raise ValueError("Нужно проверить принадлежность и показание одометра 1С")
    base = history.readings[-1].gps_from
    async with sessions() as session:
        evidence = await session.get(StelsBindingEvidence, plate)
        if not evidence or not evidence.verified_since or not evidence.verified_at:
            raise ValueError("Изменилось подтверждение установки СТЕЛС")
        current, checked = _utc(evidence.verified_since), _utc(evidence.verified_at)

    async def check(session):
        # Called again under the writer lock after each response. A transfer,
        # cancellation or concurrent import must not publish the stale download.
        stamp = await session.get(ServiceMeta, "fleet.order_register_at")
        entry = await session.get(StelsBindingEvidence, plate)
        if (stamp is None or datetime.fromisoformat(stamp.value) != register
                or await session.get(ServiceMeta, "fleet.order_register_incomplete")
                or not entry or not entry.verified_at or not entry.verified_since
                or (_utc(entry.verified_since), _utc(entry.verified_at)) != (current, checked)
                or tuple(await validated_assignments(session, now=now, plate=plate)) != recovery.proofs):
            raise ValueError("За время загрузки изменился журнал или подтверждение установки СТЕЛС")

    registry = None

    async def authorize():
        nonlocal registry
        seen = await _check_registry(client, proof)
        if registry is not None and seen != registry:
            raise ValueError("За время загрузки изменился профиль трекера в реестре СТЕЛС")
        registry = seen
        async with sessions() as session:
            await check(session)

    cutoff = day_bounds(now.astimezone(MOSCOW).date())[0]
    ledger = MileageLedger(sessions)
    attempts = await _pending_days(ledger, plate, proof.uid, base, cutoff, recovery.prior(current), now)
    stored = 0
    for attempt in attempts[:budget]:
        track = await _collect_day(attempt, client, proof.uid, now, authorize)
        await authorize()
        if await ledger.save_day(plate, proof.uid, track, checked_at=now,
                                 binding_since=attempt.binding_since, proof_check=check):
            stored += 1
    return stored
