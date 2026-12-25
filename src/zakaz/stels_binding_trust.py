"""Cross-check a saved STELS binding before using it for ТО or GPS calibration."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from zakaz.active_fleet import ActiveCar, ActiveFleet
from zakaz.mileage_fleet import (
    AUTO_IDENTITY_BASIS,
    FULL_VIN_BASIS,
    GPS_BINDING_ISSUE,
    ROSTER_BASIS,
    SUFFIX_BASIS,
    StelsBindingPeriod,
    StelsIdentityCache,
)
from zakaz.oil_store import card_code
from zakaz.service import aware
from zakaz.stels_identity_cache import (
    IDENTITY_RECHECK,
    OFFICIAL_PLATE,
    TRANSFERRED,
    load_stels_identity_metadata_for_fleet,
)

VIN_SUFFIX_ISSUE = "Уникальность окончания VIN СТЕЛС не подтверждена по всем трём базам 1С."
_VIN_BASES = {SUFFIX_BASIS: "stels_vin_suffix", FULL_VIN_BASIS: "stels_full_vin"}


def gps_period_has_proof(period: StelsBindingPeriod, matches: Sequence[StelsIdentityCache]) -> bool:
    """Today's identity alone cannot authenticate yesterday's kilometres."""
    basis = period.basis.strip()
    if basis == AUTO_IDENTITY_BASIS:
        # Older automatic periods did not record which check passed at the time.
        return False
    if basis == ROSTER_BASIS:
        return not matches or (len(matches) == 1 and matches[0].paused_at is not None
                               and matches[0].pause_reason == OFFICIAL_PLATE
                               and aware(matches[0].paused_at) <= aware(period.valid_from))
    if basis not in _VIN_BASES:
        return bool(basis)  # independently dated manual installation
    if len(matches) != 1 or aware(matches[0].first_confirmed_at) > aware(period.valid_from):
        return False
    identity = matches[0]
    if period.valid_to is not None:
        # An attested, closed interval keeps its original proof when the
        # same vehicle and device later acquire a different form of evidence.
        return (identity.paused_at is None or
                (identity.pause_reason in {OFFICIAL_PLATE, TRANSFERRED}
                 and aware(identity.paused_at) >= aware(period.valid_to)))
    return identity.paused_at is None and identity.source == _VIN_BASES[basis]


async def binding_identities(session: AsyncSession) -> dict[tuple[str, str, str], list[StelsIdentityCache]]:
    # 1C may group the same card number with spaces. Never overwrite a second
    # claim or mistake a spaced code for a tracker with no fallback identity.
    by_key = defaultdict(list)
    for (plate, uid, code), record in (await load_stels_identity_metadata_for_fleet(session)).items():
        by_key[plate, uid, card_code(code)].append(record)
    return by_key


async def saved_period_trusted(session, period, active, now):
    """Apply the same historical guard in the local read-only diagnostics."""
    car = active.unique(period.plate)
    if car is None or card_code(period.vehicle_code) != car.code:
        return False
    if period.valid_to is None:
        from zakaz.mileage_fleet import StelsBindingEvidence
        from zakaz.stels_observation import last_observations, observed_proof

        obs = (await last_observations(session)).get(period.plate)
        evidence = await session.get(StelsBindingEvidence, period.plate)
        if obs is not None:
            if not evidence or not evidence.verified_at:
                return False
            period = observed_proof(period, obs, car, evidence.verified_at)
            if period is None:
                return False
    records = await binding_identities(session)
    matches = records.get((period.plate, period.uid, car.code), ())
    return binding_identity_issue(period, matches, car, active, now, now, historical=True) is None


def binding_identity_issue(
    period: StelsBindingPeriod, matches: Sequence[StelsIdentityCache], card: ActiveCar,
    active: ActiveFleet, checked: datetime, now: datetime, *, historical: bool = False,
) -> str | None:
    basis = period.basis.strip()
    if not basis or len(matches) > 1:
        return GPS_BINDING_ISSUE
    if not matches:
        return GPS_BINDING_ISSUE if basis == AUTO_IDENTITY_BASIS or basis in _VIN_BASES else None
    identity = matches[0]
    if identity.source not in {"stels_full_vin", "stels_vin_suffix"}:
        return GPS_BINDING_ISSUE
    if card.vin and identity.vin != card.vin:
        return GPS_BINDING_ISSUE
    if historical and basis in _VIN_BASES and period.valid_to is not None:
        return None if card.vin and gps_period_has_proof(period, matches) else GPS_BINDING_ISSUE
    if identity.paused_at is not None:
        # Today's direct proof doesn't establish a past inferred match.
        if historical and not gps_period_has_proof(period, matches):
            return GPS_BINDING_ISSUE
        if identity.pause_reason == OFFICIAL_PLATE and aware(identity.paused_at) <= checked:
            return None
        return GPS_BINDING_ISSUE
    confirmed = aware(identity.last_confirmed_at)
    if (not card.vin or not aware(identity.first_confirmed_at) <= confirmed <= checked
            or min(aware(identity.check_due_at), confirmed + IDENTITY_RECHECK) <= now):
        return GPS_BINDING_ISSUE
    if identity.source == "stels_vin_suffix" and not active.suffix_is_unique(identity.vin):
        return VIN_SUFFIX_ISSUE
    if historical and not gps_period_has_proof(period, matches):
        return GPS_BINDING_ISSUE
    return None
