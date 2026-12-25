import asyncio
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.maintenance_source import MileageReading
from zakaz.mileage_day import DayTrack, day_bounds
from zakaz.mileage_ledger import MileageLedger, MileageReadingRow, StelsTrackVersion
from zakaz.storage import Base

DAY = date(2026, 11, 26)
START, END = day_bounds(DAY)
H = timedelta(hours=1)
STAMP = END + H


def sample(legs):
    segments = tuple(
        (int((START + a * H).timestamp() * 1000), int((START + b * H).timestamp() * 1000), km)
        for a, b, km in legs
    )
    extent = [t for leg in legs for t in leg[:2]]
    return DayTrack(
        DAY,
        segments,
        len(set(extent)),
        START + min(extent) * H if extent else None,
        START + max(extent) * H if extent else None,
        "partial" if extent else "no_data",
    )


@pytest.fixture
async def ledger(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pilot.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield MileageLedger(async_sessionmaker(engine))
    finally:
        await engine.dispose()


async def test_whole_versions_keep_observations_without_overlay_or_stale_replacement(ledger):
    first = sample([(0, 1, 15), (1, 2, 5)])
    newer = sample([(0, 2, 11), (3, 4, 7)])
    key = dict(binding_since=START)
    assert await ledger.save_day("car", "A", first, checked_at=STAMP, **key)
    assert await ledger.save_day("car", "A", newer, checked_at=STAMP + H, **key)
    assert not await ledger.save_day("car", "A", sample([(0, 6, 100)]), checked_at=STAMP, **key)
    assert await ledger.save_day("car", "A", sample([]), checked_at=STAMP + 2 * H, **key)
    assert await ledger.save_day("car", "A", newer, checked_at=STAMP + 3 * H, **key)
    async with ledger.sessions() as session:
        versions = (await session.scalars(select(StelsTrackVersion))).all()
        assert sorted((v.km, v.usable) for v in versions) == [(0, True), (18, True), (20, True), (100, False)]
    states = await ledger.day_states("car", "A", DAY, DAY, **key)
    assert states[DAY].checked_at == STAMP + 3 * H
    span = await ledger.distance("car", "A", START, END, **key)
    assert (span.km, span.covered_seconds, span.partial_days, span.missing_days) == (18, 3 * 3600, 1, 0)
    since_service = await ledger.distance("car", "A", START + 1.5 * H, END, **key)
    assert since_service.km == 9.75
    assert since_service.last_at == START + 4 * H
    present = await ledger.distance("car", "A", START + 3 * H, START + 3.5 * H, **key)
    assert present.km == 3.5 and present.partial_days == 0 and present.last_at == START + 3.5 * H


async def test_equal_coverage_different_whole_versions_need_review(ledger):
    key = dict(binding_since=START)
    await ledger.save_day("car", "A", sample([(0, 1, 15)]), checked_at=STAMP, **key)
    await ledger.save_day("car", "A", sample([(0, 1, 25)]), checked_at=STAMP + H, **key)
    assert (await ledger.day_states("car", "A", DAY, DAY, **key))[DAY].status == "track_review"
    dispute = await ledger.distance("car", "A", START, END, **key)
    assert (dispute.segments, dispute.missing_days) == (0, 1)
    await ledger.save_day("car", "A", sample([(0, 1, 15), (1, 2, 5)]), checked_at=STAMP + 2 * H, **key)
    resolved = await ledger.distance("car", "A", START, END, **key)
    assert (resolved.segments, resolved.km) == (2, 20)


async def test_transfer_day_preserves_each_uid_and_discards_segments_crossing_installation(ledger):
    transfer = START + 2.5 * H
    old_track = sample([(0, 2, 20), (2, 3, 100)])
    new_track = sample([(2, 3, 100), (3, 4, 10)])
    assert await ledger.save_day("car", "A", old_track, checked_at=STAMP, binding_since=START)
    assert await ledger.save_day("car", "B", new_track, checked_at=STAMP, binding_since=transfer)
    old = await ledger.distance("car", "A", START, END, binding_since=START, binding_until=transfer)
    new = await ledger.distance("car", "B", START, END, binding_since=transfer)
    assert old.km == 20
    assert new.km == 10
    assert old.partial_days == new.partial_days == 1


async def test_missing_days_stationary_day_and_parallel_retries(ledger):
    key = dict(binding_since=START)
    empty = sample([])
    assert await ledger.save_day("car", "A", empty, checked_at=STAMP, **key)
    before = await ledger.distance("car", "A", START, END + timedelta(days=1), **key)
    assert (before.km, before.segments, before.missing_days) == (0, 0, 2)
    track = replace(sample([(0, 24, 0)]), state="complete")
    result = await asyncio.gather(
        *(ledger.save_day("car", "A", track, checked_at=STAMP + H, **key) for _ in range(2))
    )
    assert sorted(result) == [False, True]
    after = await ledger.distance("car", "A", START, END + timedelta(days=1), **key)
    assert (after.km, after.covered_seconds, after.partial_days, after.missing_days) == (
        0,
        86400,
        0,
        1,
    )
    assert (await ledger.day_states("car", "A", DAY, DAY, **key))[DAY].status == "complete"
    with pytest.raises(ValueError):
        await ledger.save_day("car", "A", sample([(0, 1, 4), (0, 2, 1)]), checked_at=STAMP + 2 * H, **key)


async def test_readings_correct_withdraw_restore_and_reject_delayed_snapshot(ledger):
    first = MileageReading("doc1", START, START, 1000, False, ())
    second = MileageReading("doc2", START + H, START + H, 1020, False, ("engine",))
    assert await ledger.save_readings("car", [first, second], checked_at=STAMP)
    corrected = replace(second, mileage=1012)
    assert await ledger.save_readings("car", [corrected], checked_at=STAMP + H)
    assert not await ledger.save_readings("car", [first, second], checked_at=STAMP)
    assert await ledger.readings("car") == [corrected]
    async with ledger.sessions() as session:
        assert (
            await session.scalar(
                select(MileageReadingRow.active).where(MileageReadingRow.event_id == "doc1")
            )
        ) is False
    with pytest.raises(ValueError):
        await ledger.save_readings("car", [first, first], checked_at=STAMP + 2 * H)
    assert await ledger.readings("car") == [corrected]
    assert await ledger.save_readings("car", [], checked_at=STAMP + 2 * H)
    assert await ledger.readings("car") == []
    assert not await ledger.save_readings("car", [first], checked_at=STAMP + H)
    assert await ledger.save_readings("car", [first, corrected], checked_at=STAMP + 3 * H)
    assert await ledger.readings("car") == [first, corrected]


def test_migration_from_0015_matches_all_five_models_and_leaves_old_data(tmp_path):
    db = tmp_path / "migration.db"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(
        settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{db}"),
        configure_logger=False,
    )
    command.upgrade(config, "0015_fill_queue_archive")
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("create table preexisting (value text)")
            conn.exec_driver_sql("insert into preexisting values ('retained')")
        command.upgrade(config, "0016_daily_mileage")
        with engine.connect() as conn:
            inspector = inspect(conn)
            names = {n for n in inspector.get_table_names() if n.startswith("mileage_")}
            assert names == {
                "mileage_days",
                "mileage_readings",
                "mileage_reading_batches",
                "mileage_vehicles",
                "mileage_comparisons",
            }
            for n in names:
                assert {c["name"] for c in inspector.get_columns(n)} == set(
                    Base.metadata.tables[n].columns.keys()
                )
        command.downgrade(config, "0015_fill_queue_archive")
        with engine.connect() as conn:
            assert conn.exec_driver_sql("select value from preexisting").scalar_one() == "retained"
            assert not names.intersection(inspect(conn).get_table_names())
    finally:
        engine.dispose()


def test_added_track_history_preserves_original_daily_track_on_upgrade(tmp_path):
    db = tmp_path / "migration.db"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(
        settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{db}"),
        configure_logger=False,
    )
    command.upgrade(config, "0022_engine_due_receipts")
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "insert into mileage_days values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("car", "2026-11-26", "tracker", "partial", 7.5, 2, 1, 1500,
                 None, None, "2026-11-27 12:00:00", b"legacy-segments"),
            )
            before = conn.exec_driver_sql("select * from mileage_days").all()
        command.upgrade(config, "0023_stels_track_history")
        with engine.connect() as conn:
            inspector = inspect(conn)
            for name in ("mileage_stels_track_versions", "mileage_stels_binding_periods"):
                assert {c["name"] for c in inspector.get_columns(name)} == set(Base.metadata.tables[name].columns.keys())
                assert conn.exec_driver_sql(f"select count(*) from {name}").scalar_one() == 0
            assert conn.exec_driver_sql("select * from mileage_days").all() == before
    finally:
        engine.dispose()
