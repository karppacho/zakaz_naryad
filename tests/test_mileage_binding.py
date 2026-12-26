import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.mileage_daily import _claim
from zakaz.mileage_fleet import MileageVehicle

DAY = date(2026, 11, 23)
NOW = datetime(2026, 11, 24, tzinfo=UTC)
A, B = "А123ВС00", "А124ВС00"


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bindings.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(MileageVehicle.__table__.create)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.parametrize(("code", "uid"), [
    ("car-new", "tracker-1"), ("car-1", "tracker-new"), ("car-\t1", "tracker-new"),
])
async def test_previously_bound_identity_is_reserved_even_in_review(sessions, code, uid):
    assert await _claim(sessions, A, "car-1", "tracker-1", DAY, NOW, "") == DAY
    later = NOW + timedelta(days=1)
    await _claim(sessions, A, None, None, DAY, later, "Старый госномер отсутствует")
    assert await _claim(sessions, B, code, uid, DAY, later, "") is None
    async with sessions() as s:
        original, rejected = [await s.get(MileageVehicle, plate) for plate in (A, B)]
        assert (original.vehicle_code, original.uid) == ("car-1", "tracker-1")
        assert (rejected.vehicle_code, rejected.uid, rejected.status) == (None, None, "binding_review")
    assert await _claim(sessions, A, "car-1", "tracker-1", DAY, later, "") == DAY
    assert await _claim(sessions, B, "car-2", "tracker-2", DAY, later, "") == DAY


async def test_two_concurrent_plates_cannot_acquire_one_tracker(sessions):
    results = await asyncio.gather(*(
        _claim(sessions, plate, f"car-{i}", "tracker-shared", DAY, NOW, "")
        for i, plate in enumerate((A, B))
    ))
    assert results.count(DAY) == results.count(None) == 1
    async with sessions() as s:
        rows = (await s.scalars(select(MileageVehicle))).all()
        assert len(rows) == 2
        assert sorted((row.uid or "", row.status) for row in rows) == [
            ("", "binding_review"), ("tracker-shared", "pending"),
        ]
