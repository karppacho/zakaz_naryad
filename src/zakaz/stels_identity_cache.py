"""Persist STELS VIN matches and recheck them against the current registry."""

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import inspect, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.fill_jobs import lock_sqlite_writer
from zakaz.fleet_suffix import SuffixCheck
from zakaz.mileage_fleet import (
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsIdentityRun,
    _utc,
)
from zakaz.oil_store import card_code
from zakaz.stels import StelsError, StelsObject
from zakaz.stels_identity import (
    IdentityCatalogCard,
    IdentityOrder,
    StelsIdentityMatch,
    build_catalog_index,
    build_identity_profiles,
    cached_identity_is_current,
    official_identity_agrees,
    propose_identity_matches,
)
from zakaz.storage import FleetOrderRow

IDENTITY_RECHECK = timedelta(days=7)
TRANSFERRED = "Перенос трекера подтверждён по госномеру и VIN."
UID_MISSING = "Трекер не найден в текущем реестре СТЕЛС."
EVIDENCE_CHANGED = "Изменились сведения о трекере, VIN или карточке 1С. Связь со СТЕЛС требует проверки."
OWNERSHIP_CHANGED = "У машины или трекера уже есть другая привязка. Проверьте установку перед переносом."
OFFICIAL_PLATE = "Связь подтверждается по отдельному полю госномера СТЕЛС."


@dataclass(frozen=True)
class IdentityResolution:
    mapped: dict[str, str]
    vehicle_codes: dict[str, str]
    details: dict[str, str]
    blocked: set[str]
    obsolete: bool = False
    suffix_plates: frozenset[str] = frozenset()


async def has_stels_identity_cache(session: AsyncSession) -> bool:
    connection = await session.connection()
    return await connection.run_sync(lambda conn: inspect(conn).has_table(StelsIdentityRun.__tablename__))


async def load_stels_identity_run(session: AsyncSession) -> StelsIdentityRun | None:
    if await has_stels_identity_cache(session):
        return await session.get(StelsIdentityRun, 1)
    return None


async def stels_identity_run_is_current(session: AsyncSession, now: datetime) -> bool:
    """Check after locking the binding transaction for a cache-enabled run."""
    checked_at = await session.scalar(select(StelsIdentityRun.checked_at).where(StelsIdentityRun.id == 1))
    return checked_at is not None and _utc(checked_at) == now


def _latest_identity():
    return select(StelsIdentityCache).order_by(
        StelsIdentityCache.plate,
        StelsIdentityCache.paused_at.is_not(None),
        StelsIdentityCache.last_confirmed_at.desc(),
        StelsIdentityCache.uid,
        StelsIdentityCache.vehicle_code,
    )


async def load_stels_identity_metadata(
    session: AsyncSession, plate: str, *, uid: str | None = None, vehicle_code: str | None = None,
) -> StelsIdentityCache | None:
    if not await has_stels_identity_cache(session):
        return None
    statement = _latest_identity().where(StelsIdentityCache.plate == plate)
    if uid is not None:
        statement = statement.where(StelsIdentityCache.uid == uid)
    if vehicle_code is not None:
        matches = [row for row in await session.scalars(statement)
                   if card_code(row.vehicle_code) == card_code(vehicle_code)]
        return matches[0] if len(matches) == 1 else None
    return await session.scalar(statement.limit(1))


async def load_stels_identity_metadata_for_fleet(
    session: AsyncSession,
) -> dict[tuple[str, str, str], StelsIdentityCache]:
    if not await has_stels_identity_cache(session):
        return {}
    return {
        (row.plate, row.uid, row.vehicle_code): row
        for row in await session.scalars(select(StelsIdentityCache))
    }


def _digest(value) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class _BindingOwners:
    def __init__(self, vehicles):
        self.vehicles = {plate: (uid, card_code(code) if code else None) for plate, uid, code in vehicles}
        self.by_uid = {}
        self.by_code = {}
        for plate, (uid, code) in self.vehicles.items():
            if uid:
                self.by_uid.setdefault(uid, set()).add(plate)
            if code:
                self.by_code.setdefault(code, set()).add(plate)

    def allows(self, plate, uid, code):
        code = card_code(code) if code else None
        old = self.vehicles.get(plate, (None, None))
        return (old in ((None, None), (uid, code))
                and not (self.by_uid.get(uid, set()) - {plate} or self.by_code.get(code, set()) - {plate}))

    def owns(self, plate, uid, code):
        return self.vehicles.get(plate) == (uid, card_code(code) if code else None)


def _identity_match(row: StelsIdentityCache) -> StelsIdentityMatch:
    return StelsIdentityMatch(uid=row.uid, plate=row.plate, car_code=row.vehicle_code, vin=row.vin, source=row.source)


def _confirm(row, match, fingerprint, now):
    row.source = match.source
    row.fingerprint = fingerprint
    row.last_confirmed_at = now
    row.check_due_at = now + IDENTITY_RECHECK
    row.paused_at = None
    row.pause_reason = None


def _pause(row, reason, now):
    if row.paused_at is not None and row.pause_reason == TRANSFERRED:
        if reason != OFFICIAL_PLATE:
            return
        row.paused_at = now
    if row.paused_at is None:
        row.paused_at = now
    row.pause_reason = reason


async def _suspend_binding_period(session, row, now):
    """Stop the verified interval even if the remaining daily collection fails."""
    vehicle = await session.get(MileageVehicle, row.plate, with_for_update=True)
    if (vehicle is None or _utc(vehicle.checked_at) > now
            or vehicle.uid != row.uid or card_code(vehicle.vehicle_code or "") != card_code(row.vehicle_code)):
        return
    period = await session.scalar(select(StelsBindingPeriod).where(
        StelsBindingPeriod.plate == row.plate, StelsBindingPeriod.valid_to.is_(None),
    ))
    if period is not None and (period.uid != row.uid or card_code(period.vehicle_code) != card_code(row.vehicle_code)):
        return
    evidence = await session.get(StelsBindingEvidence, row.plate)
    if period is not None:
        start = _utc(period.valid_from)
        verified = evidence.verified_at if evidence is not None else None
        period.valid_to = max(start, _utc(verified)) if verified is not None else start
        from zakaz.stels_observation import close_observed_period

        await close_observed_period(session, period, now=now)
    if evidence is not None:
        evidence.verified_at = None
        evidence.verified_since = None


async def _load_order_evidence(session):
    statement = select(
        FleetOrderRow.plate, FleetOrderRow.vin, FleetOrderRow.vin_conflict,
        FleetOrderRow.vehicle_code, FleetOrderRow.vehicle_match_evidence,
    ).where(or_(
        FleetOrderRow.vin.is_not(None), FleetOrderRow.vin_conflict,
        FleetOrderRow.vehicle_code.is_not(None), FleetOrderRow.vehicle_match_evidence.is_not(None),
    ))
    return [IdentityOrder(*row) for row in await session.execute(statement)]


def _candidate_state(profiles, catalog, owners):
    candidates = {}
    for uid, profile in profiles.items():
        plate = profile.candidate_plate
        if plate is None:
            continue
        cards = catalog.get(plate, ())
        code = card_code(cards[0].car_code) if len(cards) == 1 else None
        allowed = code is not None and owners.allows(plate, uid, code)
        candidates[uid] = (profile.fingerprint, (plate, uid, code), allowed)
    return candidates


def _candidate_digest(candidates, catalog_rows, cached, owners):
    return _digest([
        sorted((uid, fingerprint, allowed, key not in cached and owners.owns(*key))
               for uid, (fingerprint, key, allowed) in candidates.items()),
        catalog_rows,
    ])


def _keep_matches(session, matches, profiles, catalog, owners, cached, eligible, now):
    confirmed = {}
    details = {}
    prior_plates = {row.plate for row in cached.values()}
    prior_vins = {row.vin for row in cached.values()}
    for uid, match in matches.items():
        key = (match.plate, uid, card_code(match.car_code))
        row = cached.get(key)
        reserved = row is None and (match.plate in prior_plates or match.vin in prior_vins)
        if uid not in eligible or (reserved and not owners.owns(*key)):
            details[match.plate] = OWNERSHIP_CHANGED
            continue
        if row is not None and row.vin != match.vin:
            details[match.plate] = EVIDENCE_CHANGED
            continue
        profile = profiles[uid]
        if row is None:
            row = StelsIdentityCache(plate=match.plate, uid=uid, vehicle_code=match.car_code,
                                     vin=match.vin, first_confirmed_at=now)
            session.add(row)
            cached[key] = row
            _confirm(row, match, profile.fingerprint, now)
        elif (row.paused_at is not None or _utc(row.check_due_at) <= now or row.source != match.source
              or not cached_identity_is_current(_identity_match(row), profile, row.fingerprint, catalog)):
            _confirm(row, match, profile.fingerprint, now)
        confirmed[row.plate] = row
    return confirmed, details


def _reconcile_cached_rows(rows, profiles, catalog, owners, confirmed, details, full_check, now, veto):
    latest = {}
    for row in rows:
        if owners.owns(row.plate, row.uid, row.vehicle_code):
            latest[row.plate] = row
        else:
            latest.setdefault(row.plate, row)
    blocked = set()
    suspend = []
    for row in rows:
        plate = row.plate
        if confirmed.get(plate) is row:
            continue
        if latest[plate] is not row:
            if row.paused_at is None:
                _pause(row, OWNERSHIP_CHANGED, now)
            continue
        profile = profiles.get(row.uid)
        can_bind = owners.allows(plate, row.uid, row.vehicle_code)
        match = _identity_match(row)
        if (row.uid not in veto and not full_check and row.paused_at is None and can_bind
                and cached_identity_is_current(match, profile, row.fingerprint, catalog)):
            confirmed[plate] = row
            continue
        cards = catalog.get(plate, ())
        if (row.uid not in veto and can_bind and len(cards) == 1
                and card_code(cards[0].car_code) == card_code(row.vehicle_code)
                and (not cards[0].vin or cards[0].vin == match.vin)
                and official_identity_agrees(match, profile)):
            _pause(row, OFFICIAL_PLATE, now)
            continue
        if not can_bind:
            reason = OWNERSHIP_CHANGED
        else:
            reason = UID_MISSING if profile is None else EVIDENCE_CHANGED
            blocked.add(plate)
            details.setdefault(plate, reason)
        _pause(row, reason, now)
        if owners.owns(plate, row.uid, row.vehicle_code):
            suspend.append(row)
    return blocked, suspend


async def resolve_stels_identity_cache(
    sessions: async_sessionmaker[AsyncSession],
    objects: Sequence[StelsObject],
    fleet: Mapping[str, Sequence[str]],
    now: datetime,
    *, vins: Mapping[tuple[str, str], str | None] | None = None,
    suffix_check: SuffixCheck | None = None, transfer_fleet=None,
) -> IdentityResolution | None:
    """Use a complete STELS registry and catalog snapshot to accept or pause fallback identities."""
    if now.utcoffset() is None:
        raise ValueError("Для проверки привязок СТЕЛС нужен часовой пояс")
    now = _utc(now)
    async with sessions.begin() as session:
        if not await has_stels_identity_cache(session):
            return None
        if not objects:
            raise StelsError("СТЕЛС не вернул реестр трекеров для проверки привязок")
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(315, 1)"))
        else:
            await lock_sqlite_writer(session)
        state = await session.get(StelsIdentityRun, 1)
        if state is not None and _utc(state.checked_at) > now:
            return IdentityResolution({}, {}, {}, set(), obsolete=True)
        catalog_rows = sorted((plate, code, (vins or {}).get((plate, code)) or "")
                              for plate, codes in fleet.items() for code in codes)
        profiles = build_identity_profiles(objects)
        # A competing card may be absent from the merged catalog. Apply its
        # veto to fast reuse too, without waiting for the weekly order scan.
        counts = Counter(obj.uid for obj in objects)
        veto = {uid for uid, p in profiles.items() if not uid.strip() or (not p.direct_plates and counts[uid] != 1)}
        rows = list(await session.scalars(_latest_identity()))
        # 1C may group the same ID with spaces. Preserve the stored primary
        # key, but never silently pick one of two equivalent claims.
        cached = {}
        for row in rows:
            key = row.plate, row.uid, card_code(row.vehicle_code)
            if key in cached:
                veto.add(row.uid)
            else:
                cached[key] = row
        if suffix_check:
            for uid, profile in profiles.items():
                if not profile.full_vins and (plate := profile.candidate_plate):
                    if any(suffix_check.contradicts(plate, tail) for tail in profile.vin_suffixes):
                        veto.add(uid)
        registry = _digest([sorted((obj.uid, obj.plate, obj.name, obj.custom_name) for obj in objects),
                            catalog_rows, sorted(veto)])
        if state is not None and _utc(state.checked_at) == now and state.registry_fingerprint != registry:
            return IdentityResolution({}, {}, {}, set(), obsolete=True)
        if transfer_fleet is not None:
            from zakaz.stels_transfer import release_transfers_locked

            await release_transfers_locked(session, objects, transfer_fleet, now=now)
            await session.flush()
        available = {k: p for k, p in profiles.items() if k not in veto}
        cards = [IdentityCatalogCard(plate, code, vin or None) for plate, code, vin in catalog_rows]
        catalog = build_catalog_index(cards)
        owners = _BindingOwners((await session.execute(select(
            MileageVehicle.plate, MileageVehicle.uid, MileageVehicle.vehicle_code,
        ))).all())
        candidates = _candidate_state(available, catalog, owners)
        eligible = {uid for uid, (_, _, allowed) in candidates.items() if allowed}
        candidate_fingerprint = _candidate_digest(candidates, catalog_rows, cached, owners)
        overdue = state is None or state.check_due_at is None or _utc(state.check_due_at) <= now
        full_check = bool(eligible) and (
            overdue or state.candidate_fingerprint != candidate_fingerprint
            or any(row.paused_at is None and row.uid in eligible and _utc(row.check_due_at) <= now for row in rows)
        )
        confirmed = {}
        details = {}
        if full_check:
            matches = propose_identity_matches(available, cards, await _load_order_evidence(session))
            confirmed, details = _keep_matches(session, matches, profiles, catalog, owners, cached, eligible, now)
            candidate_fingerprint = _candidate_digest(candidates, catalog_rows, cached, owners)
        blocked, suspend = _reconcile_cached_rows(rows, profiles, catalog, owners, confirmed, details,
                                                  full_check, now, veto)
        for row in suspend:
            await _suspend_binding_period(session, row, now)
        if state is None:
            state = StelsIdentityRun(id=1)
            session.add(state)
        state.checked_at = now
        state.registry_fingerprint = registry
        state.candidate_fingerprint = candidate_fingerprint
        if full_check:
            state.last_full_check_at = now
            state.check_due_at = now + IDENTITY_RECHECK
        return IdentityResolution(
            {plate: row.uid for plate, row in confirmed.items()},
            {plate: row.vehicle_code for plate, row in confirmed.items()},
            {plate: reason for plate, reason in details.items() if plate not in confirmed},
            blocked.difference(confirmed),
            suffix_plates=frozenset(plate for plate, row in confirmed.items() if row.source == "stels_vin_suffix"),
        )
