"""Exercise the daily collector against a real, disposable SQLite database."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from traceback import format_exception

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_mileage_daily import DAY, FIRST_RUN, D, H
from test_stels_recovery import _track
from typer.testing import CliRunner

from zakaz import mileage_commands, mileage_daily
from zakaz.cli import app
from zakaz.fleet_store import HistoryStore
from zakaz.mileage_day import day_bounds
from zakaz.mileage_fleet import (
    MileageVehicle,
    StelsBindingEvidence,
    StelsRosterRun,
    _utc,
    current_gps_start,
)
from zakaz.mileage_ledger import MileageLedger, StelsTrackVersion
from zakaz.one_c_search import FleetVehicle
from zakaz.stels import StelsObject
from zakaz.stels_assignment import load_assignments
from zakaz.stels_baseline import BASELINE_KEY, BASELINE_SOURCE, accept_history
from zakaz.stels_observation import StelsObservation
from zakaz.stels_recovery import load_recovery, measured_path
from zakaz.storage import Base, ServiceMeta

CARS = tuple(
    FleetVehicle(f"V{i}", f"А{i}ВС00", "Test", f"1111111{i}", f"XTA219010N1234{i}")
    for i in range(101, 104)
)


@asynccontextmanager
async def open_sessions(path, *, timeout=0.02):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": timeout})
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def seed(sessions):
    async with sessions.begin() as session:
        await (await session.connection()).run_sync(Base.metadata.create_all)
    await HistoryStore(sessions).replace_current_fleet(CARS, started_at=day_bounds(DAY)[0] - H)


class SyntheticFleet:
    def __init__(self):
        self.calls = []
        self.objects = [StelsObject(car.code, car.registration, f"{car.registration} {car.vin}") for car in CARS]

    async def list_objects(self):
        return self.objects

    async def fetch_day(self, uid, day, *, now, not_before=None):
        self.calls.append((uid, day))
        return _track(day)


async def test_three_workers_queue_writes_but_read_gps_in_parallel(tmp_path, monkeypatch):
    async with open_sessions(tmp_path / "concurrent.db") as sessions:
        await seed(sessions)
        for car in CARS:
            await mileage_daily.confirm_stels_installation(
                sessions, car.registration, car.code, car.code, effective_at=day_bounds(DAY)[0],
                basis="Synthetic installation", now=FIRST_RUN - H,
            )

        original_lock = mileage_daily._lock_bindings
        first = True

        async def hold_first_transaction(session):
            nonlocal first
            await original_lock(session)
            if first:
                first = False
                # Longer than SQLite's busy timeout, but only other collector tasks compete.
                await asyncio.sleep(0.15)

        class ConcurrentClient(SyntheticFleet):
            async def fetch_day(self, uid, day, **kwargs):
                result = await super().fetch_day(uid, day, **kwargs)
                if len(self.calls) == len(CARS):
                    all_reading.set()
                await all_reading.wait()
                return result

        all_reading = asyncio.Event()
        client = ConcurrentClient()
        monkeypatch.setattr(mileage_daily, "_lock_bindings", hold_first_transaction)
        monkeypatch.setattr(mileage_daily, "fetch_day", ConcurrentClient.fetch_day)
        result = await asyncio.wait_for(mileage_daily.run_daily(sessions, client, now=FIRST_RUN), timeout=5)
        assert result["vehicles"] == result["stored"] == 3
        assert result["errors"] == 0
        assert sorted(client.calls) == [(car.code, DAY) for car in CARS]
        async with sessions() as session:
            assert _utc((await session.get(StelsRosterRun, 1)).checked_at) == FIRST_RUN
            assert len((await session.scalars(select(StelsTrackVersion))).all()) == 3


async def test_cancellation_releases_held_writer_and_waiters(tmp_path, monkeypatch):
    database = tmp_path / "cancelled.db"
    client = SyntheticFleet()
    async with open_sessions(database) as sessions:
        await seed(sessions)
        original_lock = mileage_daily._lock_bindings
        original_stage = mileage_daily._database_stage
        waiters = 0
        all_waiting = asyncio.Event()
        writer_reserved = asyncio.Event()
        never_released = asyncio.Event()

        async def hold_writer(session):
            await original_lock(session)
            writer_reserved.set()
            await never_released.wait()

        @asynccontextmanager
        async def observe_queue(stage, writer=None):
            nonlocal waiters
            if stage == "claim_binding" and writer.locked():
                waiters += 1
                if waiters == 2:
                    all_waiting.set()
            async with original_stage(stage, writer):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(mileage_daily, "_lock_bindings", hold_writer)
            patch.setattr(mileage_daily, "_database_stage", observe_queue)
            task = asyncio.create_task(mileage_daily.run_daily(sessions, client, now=FIRST_RUN))
            try:
                await asyncio.wait_for(asyncio.gather(writer_reserved.wait(), all_waiting.wait()), timeout=5)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        async with sessions() as session:
            assert await session.get(StelsRosterRun, 1) is None
            assert not (await session.scalars(select(MileageVehicle))).all()

    async with open_sessions(database) as sessions:
        result = await mileage_daily.run_daily(sessions, client, now=FIRST_RUN)
        assert result["vehicles"] == 3 and result["errors"] == 0
        async with sessions() as session:
            assert _utc((await session.get(StelsRosterRun, 1)).checked_at) == FIRST_RUN
            assert len((await session.scalars(select(StelsObservation))).all()) == 3


async def test_busy_interruption_leaves_registry_incomplete_and_restart_preserves_proof(tmp_path, monkeypatch):
    database = tmp_path / "interrupted.db"
    client = SyntheticFleet()
    car = CARS[0]
    interrupted = FIRST_RUN + D
    async with open_sessions(database) as sessions:
        await seed(sessions)
        assert (await mileage_daily.run_daily(sessions, client, now=FIRST_RUN))["vehicles"] == 3
        assert (await accept_history(sessions, through=FIRST_RUN, now=FIRST_RUN))["accepted"] == 3
        async with sessions() as session:
            initial = set(await load_assignments(session))

        # GPS exists inside the later gap; it must not become trusted mileage after a retry.
        await MileageLedger(sessions).save_day(
            car.registration, car.code, _track(DAY + D), checked_at=FIRST_RUN, binding_since=FIRST_RUN,
        )
        original_refresh = mileage_daily._refresh
        with closing(sqlite3.connect(database)) as external_writer, monkeypatch.context() as patch:
            async def fail_second_refresh(sessions, ledger, plate, *args, **kwargs):
                if plate == CARS[1].registration:
                    external_writer.execute("BEGIN IMMEDIATE")
                await original_refresh(sessions, ledger, plate, *args, **kwargs)

            patch.setattr(mileage_daily, "_refresh", fail_second_refresh)
            with pytest.raises(mileage_daily.MileageDatabaseError) as raised:
                await mileage_daily.run_daily(sessions, client, now=interrupted, concurrency=1)

        failure = raised.value
        assert (failure.stage, failure.sqlite_errorcode, failure.sqlite_errorname) == (
            "save_vehicle", sqlite3.SQLITE_BUSY, "SQLITE_BUSY",
        )
        assert failure.__cause__ is None and failure.__suppress_context__
        assert "BEGIN IMMEDIATE" not in str(failure)
        formatted = "".join(format_exception(failure))
        assert "[SQL:" not in formatted and "database is locked" not in formatted

        async with sessions() as session:
            roster = await session.get(StelsRosterRun, 1)
            assert _utc(roster.checked_at) == FIRST_RUN
            written = await session.scalars(select(StelsObservation.plate).where(StelsObservation.checked_at == interrupted))
            assert written.all() == [car.registration]
            vehicle = await session.get(MileageVehicle, car.registration)
            evidence = await session.get(StelsBindingEvidence, car.registration)
            assert current_gps_start(vehicle, evidence, roster, interrupted) is None

    async with open_sessions(database) as sessions:
        for _ in range(2):
            assert (await mileage_daily.run_daily(sessions, client, now=interrupted))["vehicles"] == 3
        async with sessions() as session:
            assert _utc((await session.get(StelsRosterRun, 1)).checked_at) == interrupted
            observations = await session.scalars(select(StelsObservation).order_by(StelsObservation.checked_at))
            assert [_utc(row.checked_at) for row in observations] == [FIRST_RUN] * 3 + [interrupted] * 3
            assert (await session.get(ServiceMeta, BASELINE_KEY)).value == FIRST_RUN.isoformat()
            assignments = await load_assignments(session)
            assert {row for row in assignments if row.source == BASELINE_SOURCE} == initial

        ledger = MileageLedger(sessions)
        gap = (FIRST_RUN + H, FIRST_RUN + 2 * H)
        raw = await ledger.distance(car.registration, car.code, *gap, binding_since=FIRST_RUN)
        assert raw.km > 0
        recovery = (await load_recovery(sessions, interrupted))[car.registration]
        trusted = await measured_path(ledger, car.registration, car.code, *gap, interrupted,
                                      recovery=recovery, horizon=interrupted)
        assert trusted.segments == 0 and trusted.gaps == (gap,)


def test_daily_cli_reports_unknown_driver_failure_without_sql_or_values(monkeypatch):
    async def broken_sync(database, days_per_car):
        async with mileage_daily._database_stage("save_track"):
            raise OperationalError("private SQL", {"private": "parameters"}, ValueError("private driver message"))

    monkeypatch.setattr(mileage_commands, "_sync", broken_sync)
    result = CliRunner().invoke(app, ["mileage-daily"])
    assert result.exit_code == 1
    assert "ZAKAZ_DB_FAILURE stage=save_track sqlite=unknown code=-1" in result.stderr
    assert "private" not in result.stderr
