"""Release a confirmed STELS owner only when the same object identifies a different car."""

import asyncio
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.active_fleet import ActiveFleet
from zakaz.maintenance_monitor import match_objects, verified_object_bindings
from zakaz.mileage_fleet import (
    AUTOMATIC_BASES,
    MileageComparison,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityCache,
    StelsIdentityRun,
    _utc,
)
from zakaz.oil_store import card_code
from zakaz.order_vehicle_match import _key as _order_key
from zakaz.order_vehicle_match import _vehicle_document
from zakaz.order_vin import normalize_order_vin
from zakaz.stels import StelsObject
from zakaz.stels_identity import (
    _VIN_MARKER_TEXT,
    IdentityCatalogCard,
    _index_orders,
    build_identity_profiles,
    propose_identity_matches,
)
from zakaz.stels_identity_cache import _load_order_evidence
from zakaz.storage import FleetOrderRow


def _direct_matches(objects, active):
    mapped = match_objects(objects)
    return {mapped[plate]: plate for plate in verified_object_bindings(objects, mapped, active=active)}


def _target_cards(objects, active, profiles, previous_owners):
    """Filter out tracker labels that cannot even propose a change of car."""
    direct = _direct_matches(objects, active)
    counts = Counter(obj.uid for obj in objects)
    objects_by_uid = {obj.uid: obj for obj in objects}
    cards = [card for group in active.cards.values() for card in group]
    codes = Counter(card_code(car.code) for car in cards)
    vins = Counter(car.vin for car in cards if car.vin)
    candidates = {}
    for uid, owner in previous_owners.items():
        profile = profiles.get(uid)
        if profile is None or not uid.strip() or counts[uid] != 1:
            continue
        plate = direct.get(uid) or profile.candidate_plate
        if not plate or plate == owner.plate or plate in active.conflicts:
            continue
        car = active.unique(plate)
        if (car is None or not car.vin or normalize_order_vin(car.vin) != car.vin
                or vins[car.vin] != 1 or codes[card_code(car.code)] != 1
                or not card_code(car.code) or not profile.vin_agrees(car.vin)
                or profile.vin_claimed_by_other(car.vin)):
            continue
        if uid in direct:
            obj = objects_by_uid[uid]
            if profile.all_plates != {plate}:
                continue
            if not profile.label_vins and any(
                re.search(_VIN_MARKER_TEXT, field, re.IGNORECASE) for field in (obj.name, obj.custom_name)
            ):
                continue  # An unreadable/partial VIN field is not an absent field.
        candidates[uid] = car
    return direct, cards, candidates


def _source_proves_previous_car(owner, observation, car, active, now):
    if (observation is None or observation.plate != owner.plate or observation.uid != owner.uid
            or card_code(observation.vehicle_code) != card_code(owner.vehicle_code)
            or not observation.vin or normalize_order_vin(observation.vin) != observation.vin
            or observation.vin == car.vin
            or card_code(owner.vehicle_code) == card_code(car.code)
            or not observation.checked_at <= _utc(owner.checked_at) < now
            or owner.plate in active.conflicts):
        return False
    if owner.plate not in active.cards:
        return True
    previous_car = active.unique(owner.plate)
    return (previous_car is not None and card_code(previous_car.code) == card_code(owner.vehicle_code)
            and previous_car.vin in (None, observation.vin))


def _target_proof(uid, car, profile, direct, fallback, history, known_codes, active, previous_vin):
    if uid in direct:
        orders = history.get(car.plate)
        code = card_code(car.code)
        return not (
            known_codes.get(car.vin, set()) - {code}
            or (orders and (
                orders.conflict or (orders.order_vins | orders.evidence_vins) - {car.vin}
                or orders.car_codes - {code}
            ))
        )
    match = fallback.get(uid)
    if match is None or match.vin != car.vin:
        return False
    if match.source != "stels_vin_suffix":
        return True
    check = active.suffix_check
    return bool(
        check and check.ready and active.suffix_is_unique(car.vin)
        and not any(check.contradicts(car.plate, tail) or previous_vin.endswith(tail)
                    for tail in profile.vin_suffixes)
    )


async def _independent_order_vin(session, car, certificate_unique):
    """Prove the VIN on an actual order, not a value copied from the catalogue."""
    orders = await session.scalars(select(FleetOrderRow).where(
        FleetOrderRow.plate == car.plate, FleetOrderRow.vin == car.vin,
        FleetOrderRow.vin_conflict.is_(False),
        or_(FleetOrderRow.snapshot.is_not(None), FleetOrderRow.vehicle_match_evidence.is_not(None)),
    ))
    proven = False
    for order in orders:
        evidence = order.vehicle_match_evidence or {}
        sts = evidence.get("sts")
        if car.certificate and sts and sts != car.certificate:
            return False
        linked_order = (
            car.base == "Alpha" and order.vehicle_code and card_code(order.vehicle_code) == card_code(car.code)
            and evidence.get("source") == "Alpha"
            and evidence.get("basis") in {"last_order_certificate", "reconciled_vehicle_card"}
            and _order_key(evidence.get("source_order")) == (order.plate, order.number, order.order_date)
            and isinstance(sts, str) and re.fullmatch(r"[0-9]{10}", sts)
        )
        if linked_order and normalize_order_vin(evidence.get("printed_vin")) == car.vin:
            proven = True

        if not (order.snapshot or {}).get("source_identity_verified"):
            continue
        try:
            order_sts, document_vins, _ = await asyncio.to_thread(_vehicle_document, order)
        except ValueError:
            return False
        if document_vins - {car.vin} or (car.certificate and order_sts and order_sts != car.certificate):
            return False
        if document_vins == {car.vin} and order_sts and (
            (certificate_unique and order_sts == car.certificate) or (linked_order and order_sts == sts)
        ):
            proven = True
    return proven


def _latest_binding_matches(period, uid, code):
    return bool(period and period.uid == uid and card_code(period.vehicle_code) == code
                and period.basis in AUTOMATIC_BASES)


def _can_rebind(target, car, uid, previous, period, checked, *, full_vin):
    """Prove that the previous identity on this plate was unambiguously released."""
    if target is None or target.status != "binding_review" or previous is None:
        return False
    # Only a proven transfer clears both keys of an already observed vehicle.
    # An unverified placeholder has no observed identity or binding period, and
    # a manual transfer preserves the code on the previous vehicle.
    code = card_code(car.code)
    if not _latest_binding_matches(period, previous.uid, code) or period.valid_to is None:
        return False
    end = _utc(period.valid_to)
    return (
        previous.plate == car.plate and card_code(previous.vehicle_code) == code and previous.vin == car.vin
        and _utc(period.valid_from) <= previous.checked_at <= end <= _utc(target.checked_at)
        and (end <= checked if previous.uid == uid else full_vin)
    )


def _compatible_cache(rows, car, uid, rebinding):
    from zakaz.stels_identity_cache import OFFICIAL_PLATE, TRANSFERRED

    key = car.plate, card_code(car.code), car.vin
    return len({row.uid for row in rows}) == len(rows) and all(
        (row.plate, card_code(row.vehicle_code), row.vin) == key
        and (row.uid == uid or (rebinding and row.paused_at is not None
                               and row.pause_reason in {TRANSFERRED, OFFICIAL_PLATE}))
        for row in rows
    )


def _stage_rebinding(target, evidence, uid, code, now):
    """Reserve this exact identity, without opening a GPS interval before _claim."""
    target.uid, target.vehicle_code = uid, code
    target.checked_at, target.status, target.detail = now, "pending", ""
    target.gps_km = target.through = None
    target.as_of = target.reading_at
    target.missing_days = target.partial_days = 0
    if evidence is not None:
        evidence.seen_at = evidence.verified_at = evidence.verified_since = None


async def _detach(session, owner, period, evidence, cached, checked, now):
    from zakaz.stels_identity_cache import TRANSFERRED
    from zakaz.stels_observation import close_observed_period

    if period.valid_to is None:
        period.valid_to = checked
        await close_observed_period(session, period, now=now)
    if cached is not None and cached.paused_at is None:
        cached.paused_at, cached.pause_reason = now, TRANSFERRED
    if evidence is not None:
        evidence.seen_at = evidence.verified_at = evidence.verified_since = None
    owner.uid = owner.vehicle_code = None
    owner.checked_at, owner.status, owner.detail = now, "binding_review", TRANSFERRED
    owner.gps_km = owner.through = None
    owner.as_of = owner.reading_at
    owner.missing_days = owner.partial_days = 0
    await session.execute(update(MileageComparison).where(
        MileageComparison.plate == owner.plate, MileageComparison.active.is_(True),
    ).values(active=False))


async def release_transfers_locked(
    session: AsyncSession, objects: Sequence[StelsObject], active: ActiveFleet, *, now: datetime,
) -> set[str]:
    """Run inside the registry transaction, after its freshness/fingerprint checks."""
    from zakaz.stels_observation import last_observations

    observations = await last_observations(session)
    if not observations or not objects:
        return set()
    profiles = build_identity_profiles(objects)
    vehicles = {row.plate: row for row in await session.scalars(select(MileageVehicle))}
    uid_owners = Counter(row.uid for row in vehicles.values() if row.uid)
    code_owners = Counter(card_code(row.vehicle_code) for row in vehicles.values() if row.vehicle_code)
    previous_owners = {
        row.uid: row for row in vehicles.values()
        if row.plate in observations and row.uid and uid_owners[row.uid] == 1
        and row.vehicle_code and code_owners[card_code(row.vehicle_code)] == 1
    }
    direct, cards, candidates = _target_cards(objects, active, profiles, previous_owners)
    if not candidates:
        return set()
    orders = await _load_order_evidence(session)
    catalog = [IdentityCatalogCard(car.plate, car.code, car.vin) for car in cards]
    certificates = Counter(car.certificate for car in cards if car.certificate)
    fallback = propose_identity_matches(profiles, catalog, orders) if any(uid not in direct for uid in candidates) else {}
    history, known_codes, _ = _index_orders(orders) if candidates.keys() & direct.keys() else ({}, {}, set())

    periods = list(await session.scalars(select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from.desc())))
    latest = {}
    for period in periods:
        latest.setdefault(period.plate, period)
    cache_rows = list(await session.scalars(select(StelsIdentityCache)))
    cache_by_plate = defaultdict(list)
    cache_keys = Counter((row.plate, row.uid, card_code(row.vehicle_code)) for row in cache_rows)
    ambiguous_uids = {uid for (_, uid, _), count in cache_keys.items() if count > 1}
    for row in cache_rows:
        cache_by_plate[row.plate].append(row)

    released = set()
    for uid, car in candidates.items():
        if uid in ambiguous_uids:
            continue
        owner = previous_owners[uid]
        observation = observations.get(owner.plate)
        if not _source_proves_previous_car(owner, observation, car, active, now):
            continue
        profile = profiles[uid]
        if not _target_proof(uid, car, profile, direct, fallback, history, known_codes, active, observation.vin):
            continue
        if uid in direct and not profile.label_vins and not await _independent_order_vin(
            session, car, certificates[car.certificate] == 1,
        ):
            continue
        target = vehicles.get(car.plate)
        code = card_code(car.code)
        if code in code_owners or (target is not None and (
            target.uid is not None or target.vehicle_code is not None or _utc(target.checked_at) >= now
        )):
            continue

        checked = observation.checked_at
        old_code = card_code(owner.vehicle_code)
        old_period = latest.get(owner.plate)
        if (not _latest_binding_matches(old_period, uid, old_code)
                or _utc(old_period.valid_from) > checked
                or (old_period.valid_to is not None and not checked <= _utc(old_period.valid_to) <= now)):
            continue
        target_period = latest.get(car.plate)
        rebinding = target_period is not None or car.plate in observations
        target_evidence = None
        if rebinding:
            match = fallback.get(uid)
            full_vin = uid in direct or (match is not None and match.source == "stels_full_vin")
            if not _can_rebind(target, car, uid, observations.get(car.plate), target_period, checked,
                               full_vin=full_vin):
                continue
            target_evidence = await session.get(StelsBindingEvidence, car.plate)
            if target_evidence is not None and (target_evidence.verified_at is not None
                                                or target_evidence.verified_since is not None):
                continue
        if any(period is not old_period and (period.valid_to is None or _utc(period.valid_to) > now)
               and (period.uid == uid or period.plate in (owner.plate, car.plate)
                    or card_code(period.vehicle_code) in (old_code, code)) for period in periods):
            continue

        old_cache = [row for row in cache_by_plate[owner.plate] if row.uid == uid
                     and card_code(row.vehicle_code) == old_code]
        old_identity = old_cache[0] if old_cache else None
        if old_identity and (old_identity.vin != observation.vin
                             or _utc(old_identity.last_confirmed_at) > checked):
            continue
        reserved = [row for row in cache_rows if row.plate == car.plate or row.vin == car.vin]
        if not _compatible_cache(reserved, car, uid, rebinding):
            continue

        evidence = await session.get(StelsBindingEvidence, owner.plate)
        if evidence is not None and evidence.verified_at is not None and _utc(evidence.verified_at) > checked:
            continue
        await _detach(session, owner, old_period, evidence, old_identity, checked, now)
        if rebinding:
            _stage_rebinding(target, target_evidence, uid, car.code, now)
        released.add(owner.plate)
    return released


async def release_transfers(
    sessions: async_sessionmaker[AsyncSession], objects: Sequence[StelsObject], active: ActiveFleet, *, now: datetime,
) -> set[str]:
    """Release previous owners transactionally, without validating new GPS periods."""
    from zakaz.mileage_daily import _lock_bindings

    if now.utcoffset() is None:
        raise ValueError("Для переноса трекера СТЕЛС нужен часовой пояс")
    now = _utc(now)
    async with sessions.begin() as session:
        await _lock_bindings(session)
        run = await session.get(StelsIdentityRun, 1)
        if run is not None and _utc(run.checked_at) >= now:
            return set()
        return await release_transfers_locked(session, objects, active, now=now)
