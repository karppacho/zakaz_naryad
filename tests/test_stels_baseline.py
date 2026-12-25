from asyncio import gather
from datetime import UTC, datetime, timedelta, timezone

import pytest
import test_stels_assignment as assignment_tests
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_stels_assignment import (
    CHECKED,
    NOW,
    OTHER_PLATE,
    OTHER_VIN,
    PERIOD_START,
    PLATE,
    PROOF,
    fleet_car,
)

from zakaz.fleet_store import HistoryStore
from zakaz.mileage_fleet import (
    AUTO_IDENTITY_BASIS,
    ROSTER_BASIS,
    MileageVehicle,
    StelsBindingEvidence,
    StelsBindingPeriod,
    StelsIdentityRun,
    StelsRosterRun,
)
from zakaz.stels_assignment import (
    StelsAssignment,
    record_assignment,
    revoke_assignment,
    validated_assignments,
)
from zakaz.stels_baseline import BASELINE_KEY, BASELINE_SOURCE, accept_history
from zakaz.stels_observation import StelsObservation
from zakaz.storage import ServiceMeta

EMPTY_REPEAT = {"accepted": 0, "skipped": 0, "already_applied": 1}
ACCEPTED_ONE = {"accepted": 1, "skipped": 0, "already_applied": 0}
SKIPPED_ONE = {"accepted": 0, "skipped": 1, "already_applied": 0}
ARCHIVE_START = datetime(1970, 1, 1, tzinfo=UTC)
sessions = assignment_tests.sessions


@pytest.fixture
async def baseline_sessions(sessions):
    async with sessions.begin() as session:
        conn = await session.connection()
        await conn.run_sync(StelsObservation.__table__.create)
    return sessions


async def proofs(sessions, *, now=NOW):
    async with sessions() as session:
        return await validated_assignments(session, now=now)


@pytest.mark.parametrize("old_period", [True, False])
async def test_archive_approval_is_not_an_installation_or_a_reading(baseline_sessions, old_period):
    async with baseline_sessions.begin() as session:
        vehicle = await session.get(MileageVehicle, PLATE)
        vehicle.reading_at = CHECKED - timedelta(days=14)
        vehicle.reading_km = 73_000
        if old_period:
            session.add(StelsBindingPeriod(
                plate=PLATE, uid=PROOF.uid, vehicle_code=PROOF.vehicle_code,
                valid_from=CHECKED - timedelta(days=7), valid_to=PERIOD_START,
                basis=AUTO_IDENTITY_BASIS,
            ))

    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == ACCEPTED_ONE
    approval, = await proofs(baseline_sessions)
    assert (approval.source, approval.start, approval.end) == (BASELINE_SOURCE, ARCHIVE_START, CHECKED)
    assert (approval.plate, approval.uid, approval.vehicle_code, approval.vin) == (
        PROOF.plate, PROOF.uid, PROOF.vehicle_code, PROOF.vin,
    )
    async with baseline_sessions() as session:
        marker = await session.get(ServiceMeta, BASELINE_KEY)
        assert datetime.fromisoformat(marker.value) == CHECKED
        observation, = await session.scalars(select(StelsObservation))
        assert (observation.plate, observation.uid, observation.vehicle_code, observation.vin) == (
            PROOF.plate, PROOF.uid, PROOF.vehicle_code, PROOF.vin,
        )
        assert observation.checked_at.replace(tzinfo=UTC) == CHECKED
        assert observation.binding_since.replace(tzinfo=UTC) == PERIOD_START
        vehicle = await session.get(MileageVehicle, PLATE)
        assert vehicle.reading_km == 73_000
        assert vehicle.reading_at.replace(tzinfo=UTC) == CHECKED - timedelta(days=14)
        raw_periods = list(await session.scalars(
            select(StelsBindingPeriod).order_by(StelsBindingPeriod.valid_from),
        ))
        assert [p.basis for p in raw_periods] == (
            [AUTO_IDENTITY_BASIS, ROSTER_BASIS] if old_period else [ROSTER_BASIS]
        )
        assert raw_periods[-1].valid_from.replace(tzinfo=UTC) == PERIOD_START
        assert raw_periods[-1].valid_to is None


@pytest.mark.parametrize("through", [
    CHECKED.replace(tzinfo=None),
    CHECKED.astimezone(timezone(timedelta(hours=3))),
    CHECKED - timedelta(microseconds=1),
    CHECKED + timedelta(microseconds=1),
    NOW + timedelta(seconds=1),
])
async def test_bad_cut_does_not_consume_the_one_time_approval(baseline_sessions, through):
    with pytest.raises(ValueError):
        await accept_history(baseline_sessions, through=through, now=NOW)
    async with baseline_sessions() as session:
        assert await session.get(ServiceMeta, BASELINE_KEY) is None
        assert not list(await session.scalars(select(StelsAssignment)))
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == ACCEPTED_ONE


async def test_incomplete_or_expired_roster_cannot_consume_the_decision(baseline_sessions):
    async with baseline_sessions.begin() as session:
        session.add(StelsIdentityRun(id=1, checked_at=CHECKED + timedelta(minutes=5)))
    with pytest.raises(ValueError):
        await accept_history(baseline_sessions, through=CHECKED, now=NOW)
    async with baseline_sessions.begin() as session:
        await session.delete(await session.get(StelsIdentityRun, 1))
    with pytest.raises(ValueError):
        await accept_history(baseline_sessions, through=CHECKED, now=NOW + timedelta(days=2))
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == ACCEPTED_ONE


async def test_present_ownership_conflict_is_never_approved(baseline_sessions):
    async with baseline_sessions.begin() as session:
        session.add(StelsBindingPeriod(
            plate=OTHER_PLATE, uid=PROOF.uid, vehicle_code="002", valid_from=PERIOD_START,
            basis=ROSTER_BASIS,
        ))
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == SKIPPED_ONE
    assert await proofs(baseline_sessions) == []
    async with baseline_sessions.begin() as session:
        assert await session.get(ServiceMeta, BASELINE_KEY) is None
        await session.delete(await session.get(StelsBindingPeriod, (OTHER_PLATE, PERIOD_START)))
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == ACCEPTED_ONE


async def test_bootstrap_does_not_replace_previously_revoked_evidence(baseline_sessions):
    assert await record_assignment(baseline_sessions, PROOF, now=NOW)
    assert await revoke_assignment(baseline_sessions, PROOF, now=NOW)
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == SKIPPED_ONE
    async with baseline_sessions() as session:
        assert await session.get(ServiceMeta, BASELINE_KEY) is None
        stored, = await session.scalars(select(StelsAssignment))
        assert stored.source == PROOF.source and stored.revoked_at is not None
        assert not list(await session.scalars(select(StelsObservation)))


async def test_incomplete_vin_is_not_approved(baseline_sessions):
    await HistoryStore(baseline_sessions).replace_current_fleet((fleet_car(vin="1234567"),), started_at=NOW)
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == SKIPPED_ONE


async def test_binding_from_after_the_cut_is_not_approved(baseline_sessions):
    async with baseline_sessions.begin() as session:
        evidence = await session.get(StelsBindingEvidence, PLATE)
        evidence.verified_since = NOW
        period, = await session.scalars(select(StelsBindingPeriod))
        period.valid_from = NOW
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == SKIPPED_ONE


async def test_foreign_period_leaves_the_unknown_transfer_gap_unapproved(baseline_sessions):
    previous_check = PERIOD_START - timedelta(hours=5)
    async with baseline_sessions.begin() as session:
        session.add(StelsBindingPeriod(
            plate=OTHER_PLATE, uid=PROOF.uid, vehicle_code="002",
            valid_from=previous_check - timedelta(days=2), valid_to=previous_check, basis=ROSTER_BASIS,
        ))
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == ACCEPTED_ONE
    approval, = await proofs(baseline_sessions)
    assert (approval.start, approval.end) == (PERIOD_START, CHECKED)


async def test_concurrent_bootstraps_commit_only_one_batch(baseline_sessions):
    results = await gather(*(accept_history(baseline_sessions, through=CHECKED, now=NOW) for _ in range(2)))
    assert ACCEPTED_ONE in results and EMPTY_REPEAT in results
    assert len(await proofs(baseline_sessions)) == 1


async def test_marker_rolls_back_if_observations_cannot_be_seeded(baseline_sessions, monkeypatch):
    from zakaz import stels_observation

    async def fail(*args):
        raise RuntimeError("interrupted bootstrap")

    with monkeypatch.context() as patch:
        patch.setattr(stels_observation, "seed_observations", fail)
        with pytest.raises(RuntimeError, match="interrupted bootstrap"):
            await accept_history(baseline_sessions, through=CHECKED, now=NOW)
    async with baseline_sessions() as session:
        assert await session.get(ServiceMeta, BASELINE_KEY) is None
        assert not list(await session.scalars(select(StelsAssignment)))
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == ACCEPTED_ONE


async def test_new_roster_after_restart_cannot_extend_or_revive_history(baseline_sessions):
    assert await accept_history(baseline_sessions, through=CHECKED, now=NOW) == ACCEPTED_ONE
    approval, = await proofs(baseline_sessions)
    assert await revoke_assignment(baseline_sessions, approval, now=NOW)
    later = NOW + timedelta(minutes=1)
    await HistoryStore(baseline_sessions).replace_current_fleet(
        (fleet_car(), fleet_car("002", OTHER_PLATE, OTHER_VIN)), started_at=later,
    )
    async with baseline_sessions.begin() as session:
        (await session.get(StelsRosterRun, 1)).checked_at = later
        session.add_all([
            MileageVehicle(plate=OTHER_PLATE, uid="tracker-2", vehicle_code="002",
                           since=later.date(), checked_at=later, status="tracked"),
            StelsBindingEvidence(plate=OTHER_PLATE, seen_at=later, verified_at=later, verified_since=later),
            StelsBindingPeriod(plate=OTHER_PLATE, uid="tracker-2", vehicle_code="002",
                               valid_from=later, basis=ROSTER_BASIS),
        ])
    restarted = create_async_engine(baseline_sessions.kw["bind"].url)
    try:
        sessions_after_restart = async_sessionmaker(restarted)
        assert await accept_history(sessions_after_restart, through=later, now=later) == EMPTY_REPEAT
        assert await accept_history(sessions_after_restart, through=CHECKED, now=later) == EMPTY_REPEAT
        assert await proofs(sessions_after_restart, now=later) == []
        async with sessions_after_restart() as session:
            revoked, = await session.scalars(select(StelsAssignment))
            assert revoked.revoked_at.replace(tzinfo=UTC) == NOW
            assert datetime.fromisoformat((await session.get(ServiceMeta, BASELINE_KEY)).value) == CHECKED
    finally:
        await restarted.dispose()
