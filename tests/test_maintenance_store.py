import asyncio
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.maintenance_store import MaintenanceStore, TrackingBase
from zakaz.storage import Base

START = datetime(2026, 11, 27, 9, tzinfo=timezone(timedelta(hours=3)))
HOUR = timedelta(hours=1)


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'maintenance.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(TrackingBase.metadata.create_all)
    try:
        yield MaintenanceStore(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


async def test_only_one_commit_per_window_and_new_anchor_resets_track(store):
    outcomes = await asyncio.gather(*(store.reset_cursor("car", "stels:1", START, 1200, None)
                                      for _ in range(2)))
    assert outcomes.count(None) == 1
    cursor = next(c for c in outcomes if c)
    assert cursor.anchor_at == START.astimezone(UTC)
    assert cursor.through == START and cursor.last_point is None

    point = (START + HOUR, 55.0, 37.0, True)
    outcomes = await asyncio.gather(*(store.advance_cursor(cursor, START + HOUR, 12.5, point)
                                      for _ in range(2)))
    assert outcomes.count(None) == 1
    saved = next(c for c in outcomes if c)
    restarted = MaintenanceStore(store.sessions)
    assert await restarted.get_cursor("car") == saved
    assert saved.last_point == point
    assert saved.distance_km == 12.5 and saved.revision == cursor.revision + 1
    assert await restarted.reset_cursor("car", "stels:1", START, 1200, saved) == saved

    later = await restarted.reset_cursor("car", "stels:1", START + 2 * HOUR, 1220, saved)
    assert later.distance_km == 0 and later.through == START + 2 * HOUR and later.last_point is None
    assert await store.advance_cursor(saved, START + 3 * HOUR, 30, point) is None
    assert await store.reset_cursor("car", "stels:1", START, 1200, later) is None
    replacement = await store.reset_cursor("car", "stels:2", START + 2 * HOUR, 1220, later)
    assert replacement.uid == "stels:2" and replacement.revision > later.revision


async def test_empty_window_keeps_previous_fix_when_supplied_and_invalid_delta_is_atomic(store):
    cursor = await store.reset_cursor("car", "tracker:9", START, 700, None)
    first_fix = (START + HOUR, 51.0, 32.0, False)
    cursor = await store.advance_cursor(cursor, START + HOUR, 0.0, first_fix)
    cursor = await store.advance_cursor(cursor, START + HOUR * 2, 0.0, cursor.last_point)
    assert cursor.distance_km == 0 and cursor.last_point == first_fix
    with pytest.raises(ValueError, match="Invalid mileage window"):
        await store.advance_cursor(cursor, START + HOUR * 3, float("nan"), None)
    with pytest.raises(ValueError, match="outside the mileage window"):
        await store.advance_cursor(cursor, START + HOUR * 3, 1.0, (START + HOUR * 4, 51, 32, False))
    assert await store.get_cursor("car") == cursor


async def test_separate_database_retains_tracking_after_reopen(tmp_path):
    assert "maintenance_tracking" not in Base.metadata.tables
    url = f"sqlite+aiosqlite:///{tmp_path / 'tracking.db'}"
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(TrackingBase.metadata.create_all)
        store = MaintenanceStore(async_sessionmaker(engine))
        initial = await store.reset_cursor("car", "uid", START, 1500, None)
        cursor = await store.advance_cursor(initial, START + HOUR, 2.5, (START + HOUR, 55, 37, False))
    finally:
        await engine.dispose()

    reopened = create_async_engine(url)
    try:
        async with reopened.begin() as conn:
            await conn.run_sync(TrackingBase.metadata.create_all)
            assert await conn.run_sync(lambda sync: inspect(sync).get_table_names()) == ["maintenance_tracking"]
        assert await MaintenanceStore(async_sessionmaker(reopened)).get_cursor("car") == cursor
    finally:
        await reopened.dispose()
