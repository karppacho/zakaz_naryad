"""The daily collector resumes short-VIN proof as soon as all directories are fresh."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.active_fleet import load_active_fleet
from zakaz.fleet_store import HistoryStore
from zakaz.mileage_daily import run_daily
from zakaz.mileage_fleet import (
    AUTO_IDENTITY_BASIS,
    SUFFIX_BASIS,
    MileageVehicle,
    StelsBindingPeriod,
    _utc,
)
from zakaz.mileage_ledger import MileageLedger
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.stels import GpsPoint, StelsObject
from zakaz.stels_assignment import load_assignments
from zakaz.stels_baseline import BASELINE_KEY, BASELINE_SOURCE, accept_history
from zakaz.stels_identity_cache import load_stels_identity_run
from zakaz.stels_observation import OBSERVED_SOURCE, StelsObservation
from zakaz.stels_recovery import load_recovery, measured_path
from zakaz.storage import Base, FleetOrderRow, ServiceMeta, VehicleHistoryRow

HOUR = timedelta(hours=1)
START = datetime(2026, 12, 23, 11, 15, tzinfo=UTC)  # 14:15 MSK
LAST_FRESH = START + 6 * HOUR
EXPIRED = LAST_FRESH + timedelta(microseconds=1)
TAIL_CAR = FleetVehicle("R01", "А123ВС77", "Car", "1111111111", "XTA219010N1234567")
DIRECT_CAR = FleetVehicle("R02", "В456ЕК77", "Car", "1111111112", "XTA219010N1765432")
BETA_CAR = FleetVehicle("A01", "Е765КМ77", "Car", "1111111113", "XTA219010N1123456")
GAMMA_CAR = FleetVehicle("M01", "М987НО77", "Car", "1111111114", "XTA219010N1654321")
COLLISION = FleetVehicle("M02", "Х522УР77", "Car", "1111111115", "XTA219010N2234567")
TAIL_UID = "tail-tracker"
DIRECT_UID = "direct-tracker"


class SyntheticStels:
    async def list_objects(self):
        return [
            StelsObject(TAIL_UID, f"VIN {TAIL_CAR.vin[-7:]}", TAIL_CAR.registration),
            StelsObject(DIRECT_UID, DIRECT_CAR.registration, DIRECT_CAR.registration),
        ]

    async def positions(self, uid, start, end):
        assert uid in {TAIL_UID, DIRECT_UID}
        # Return a complete interval even when identity is weak: GPS presence
        # must not turn a gap in the proof of ownership into trusted mileage.
        return [GpsPoint(start + offset * HOUR, 55 + offset / 1000, 37)
                for offset in range((end - start) // HOUR + 1)]


@asynccontextmanager
async def open_sessions(url):
    engine = create_async_engine(url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def collect(sessions, at, *, all_fresh, tail_proved):
    async with sessions() as session:
        fleet = await load_active_fleet(session, suffix_at=at)
        assert fleet.suffix_check.ready is all_fresh
        assert fleet.suffix_is_unique(TAIL_CAR.vin) is tail_proved

    assert (await run_daily(sessions, SyntheticStels(), now=at))["errors"] == 0
    async with sessions() as session:
        events = {event.plate: event for event in await session.scalars(
            select(StelsObservation).where(StelsObservation.checked_at == at),
        )}
    expected = {DIRECT_CAR.registration}
    if tail_proved:
        expected.add(TAIL_CAR.registration)
    assert events.keys() == expected
    assert _utc(events[DIRECT_CAR.registration].binding_since) == START
    return events.get(TAIL_CAR.registration)


@pytest.mark.parametrize("collision", [False, True], ids=["unique", "contested-tail"])
async def test_daily_stels_proof_recovers_after_all_three_fleet_snapshots_refresh(tmp_path, collision):
    url = f"sqlite+aiosqlite:///{tmp_path / 'stels.db'}"
    async with open_sessions(url) as sessions:
        async with sessions.begin() as session:
            await (await session.connection()).run_sync(Base.metadata.create_all)
            session.add(VehicleHistoryRow(plate=TAIL_CAR.registration, checked_at=START))
            order = OrderCandidate("1", "22.12.2026 10:00:00", TAIL_CAR.registration, 20_000)
            session.add(FleetOrderRow(
                plate=order.plate, number=order.number, order_date=order.date,
                summary=TypeAdapter(OrderCandidate).dump_json(order).decode(),
                vehicle_code=TAIL_CAR.code, vin=TAIL_CAR.vin,
            ))
        store = HistoryStore(sessions)
        await store.replace_current_fleet((TAIL_CAR, DIRECT_CAR), started_at=START - HOUR)
        await store.replace_current_fleet((BETA_CAR,), base="Beta", started_at=START - 20 * HOUR)
        await store.replace_current_fleet((GAMMA_CAR,), base="Gamma", started_at=START - 20 * HOUR)
        first = await collect(sessions, START, all_fresh=True, tail_proved=True)
        assert first.basis == SUFFIX_BASIS and _utc(first.binding_since) == START
        assert (await accept_history(sessions, through=START, now=START))["accepted"] == 2
        initial = [p for p in await load_assignments_for_tail(sessions) if p.source == BASELINE_SOURCE]
        assert len(initial) == 1 and initial[0].end == START

        edge = await collect(sessions, LAST_FRESH, all_fresh=True, tail_proved=True)
        assert _utc(edge.binding_since) == START
        await collect(sessions, EXPIRED, all_fresh=False, tail_proved=False)
        await store.replace_current_fleet((TAIL_CAR, DIRECT_CAR), started_at=START + 11 * HOUR)
        await collect(sessions, START + 12 * HOUR, all_fresh=False, tail_proved=False)
        await store.replace_current_fleet((BETA_CAR,), base="Beta", started_at=START + 13 * HOUR)
        await collect(sessions, START + 18 * HOUR, all_fresh=False, tail_proved=False)
        async with sessions() as session:
            check_before = _utc((await load_stels_identity_run(session)).last_full_check_at)
            period = await session.get(StelsBindingPeriod, (TAIL_CAR.registration, START))
            assert _utc(period.valid_to) == LAST_FRESH

    # New engine/client against the same committed data, as on a collector restart.
    async with open_sessions(url) as sessions:
        store = HistoryStore(sessions)
        resumed_at = START + 24 * HOUR
        cars = (GAMMA_CAR, COLLISION) if collision else (GAMMA_CAR,)
        await store.replace_current_fleet(cars, base="Gamma", started_at=START + 19 * HOUR)
        if collision:
            await collect(sessions, resumed_at, all_fresh=True, tail_proved=False)
            async with sessions() as session:
                disputed = await session.get(MileageVehicle, TAIL_CAR.registration)
                assert disputed.status == "binding_review"
            await store.replace_current_fleet((GAMMA_CAR,), base="Gamma", started_at=resumed_at + HOUR)
            resumed_at += 6 * HOUR

        recovered = await collect(sessions, resumed_at, all_fresh=True, tail_proved=True)
        assert (recovered.uid, recovered.vehicle_code, recovered.vin, recovered.basis) == (
            TAIL_UID, TAIL_CAR.code, TAIL_CAR.vin, SUFFIX_BASIS,
        )
        assert _utc(recovered.binding_since) == resumed_at
        if not collision:
            async with sessions() as session:
                # Refreshing identical rows doesn't need the weekly order scan.
                assert _utc((await load_stels_identity_run(session)).last_full_check_at) == check_before

    async with open_sessions(url) as sessions:
        replay = await collect(sessions, resumed_at, all_fresh=True, tail_proved=True)
        assert _utc(replay.binding_since) == resumed_at
        next_check = resumed_at + 6 * HOUR
        following = await collect(sessions, next_check, all_fresh=True, tail_proved=True)
        assert _utc(following.binding_since) == resumed_at

        async with sessions() as session:
            events = await session.scalars(select(StelsObservation).where(
                StelsObservation.plate == TAIL_CAR.registration,
            ).order_by(StelsObservation.checked_at))
            assert [_utc(event.checked_at) for event in events] == [START, LAST_FRESH, resumed_at, next_check]
            assert (await session.get(ServiceMeta, BASELINE_KEY)).value == START.isoformat()
            period = await session.get(StelsBindingPeriod, (TAIL_CAR.registration, EXPIRED))
            assert period.basis == AUTO_IDENTITY_BASIS and _utc(period.valid_to) <= resumed_at
            new_period = await session.get(StelsBindingPeriod, (TAIL_CAR.registration, resumed_at))
            assert new_period.basis == SUFFIX_BASIS and new_period.valid_to is None

        assignments = await load_assignments_for_tail(sessions)
        assert [p for p in assignments if p.source == BASELINE_SOURCE] == initial
        assert [(p.start, p.end) for p in assignments if p.source == OBSERVED_SOURCE] == [(START, LAST_FRESH)]
        recovery = (await load_recovery(sessions, next_check, plate=TAIL_CAR.registration))[TAIL_CAR.registration]
        assert max(window.end for window in recovery.prior(resumed_at)) == LAST_FRESH

        ledger = MileageLedger(sessions)
        gap_start, gap_end = LAST_FRESH + HOUR, LAST_FRESH + 2 * HOUR
        raw_track = await ledger.distance(TAIL_CAR.registration, TAIL_UID, gap_start, gap_end, binding_since=EXPIRED)
        assert raw_track.km > 0
        trusted = await measured_path(ledger, TAIL_CAR.registration, TAIL_UID, gap_start, gap_end, resumed_at,
                                      recovery=recovery, horizon=resumed_at)
        assert trusted.segments == 0 and trusted.gaps == ((gap_start, gap_end),)


async def load_assignments_for_tail(sessions):
    async with sessions() as session:
        return await load_assignments(session, plate=TAIL_CAR.registration)
