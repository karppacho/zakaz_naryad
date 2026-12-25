import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz import gearbox_due
from zakaz.config import Settings
from zakaz.engine_due import EngineReading, evaluate
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    OilStandardRow,
    OilVehicleRow,
    ServiceMeta,
)

PLATE = "А123ВС799"
NOW = datetime(2026, 12, 8, 7, 30, tzinfo=UTC)


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'gearbox.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
    try:
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("case", ["matched", "unknown", "wrong_model", "wrong_code", "wrong_sts", "duplicate", "blank"])
async def test_interval_requires_unique_1c_plate_and_current_gearbox_configuration(sessions, case):
    async with sessions.begin() as session:
        data = [
            CurrentFleetVehicleRow(code="1 001", registration=f"{PLATE} - 1234567890", plate=PLATE, model="VW Polo"),
            OilVehicleRow(code="1002" if case == "wrong_code" else "1001", plate=PLATE,
                          registration_certificate="9876543210" if case == "wrong_sts" else "1234567890",
                          model="Voyah Dream" if case == "wrong_model" else "Volkswagen Polo",
                          gearbox="Не указано" if case == "unknown" else "Автоматическая (АКПП)"),
            OilStandardRow(model_key="VOLKSWAGEN POLO", gearbox="АКПП", make="Volkswagen", model="Polo",
                           gearbox_interval_km=None if case == "blank" else 40_000),
        ]
        if case == "duplicate":
            data.append(CurrentFleetVehicleRow(code="5000", registration=PLATE, plate=PLATE, model="VW Polo"))
        session.add_all(data)

    assert await gearbox_due.load_gearbox_intervals(sessions) == ({(PLATE, "1001"): 40_000} if case == "matched" else {})


async def test_daily_gearbox_monitor_recovers_a_source_without_a_chat_and_survives_restart(sessions, monkeypatch):
    reading = EngineReading("stels", "1c:1001", PLATE, "1c:2026:0020", 10_000, 50_001, interval_km=40_000)
    partial = evaluate([reading], {"drivematics": "Нет свежей выгрузки"}, unit="gearbox")
    complete = evaluate([reading], {}, unit="gearbox")
    new_service = EngineReading("stels", "1c:1001", PLATE, "1c:2026:0021", 50_000, 50_001, interval_km=40_000)
    revised = evaluate([new_service], {}, unit="gearbox")
    collect = AsyncMock(side_effect=[partial, complete, complete, revised])
    monkeypatch.setattr(gearbox_due, "collect_gearbox_digest", collect)
    settings = Settings(_env_file=None, engine_due_chat_id=None, engine_due_group_enabled=False)

    assert await gearbox_due.check_gearbox_monitor(sessions, settings, NOW - timedelta(seconds=1)) == "wait"
    assert await gearbox_due.check_gearbox_monitor(sessions, settings, NOW) == "partial"
    assert await gearbox_due.check_gearbox_monitor(sessions, settings, NOW + timedelta(minutes=5)) == "recorded"
    assert await gearbox_due.check_gearbox_monitor(sessions, settings, NOW + timedelta(minutes=10)) == "recorded"
    async with sessions() as session:
        row = await session.get(ServiceMeta, gearbox_due.MONITOR_KEY)
        snapshot = json.loads(row.value)
    assert snapshot["day"] == "2026-12-08"
    assert snapshot["errors"] == {}
    [overdue] = snapshot["overdue"]
    assert (overdue["due_km"], overdue["overrun_km"], overdue["action"]) == (50_000, 1, "invite")
    assert await gearbox_due.check_gearbox_monitor(sessions, settings, NOW + timedelta(minutes=15)) == "recorded"
    async with sessions() as session:
        assert json.loads((await session.get(ServiceMeta, gearbox_due.MONITOR_KEY)).value)["overdue"] == []
    assert collect.await_count == 4
