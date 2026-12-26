"""Recheck the 1C snapshot after calculation, before reserving a real delivery."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import test_engine_due_delivery as outbox
from sqlalchemy import select

from zakaz import engine_due_daily, engine_due_delivery, gearbox_due
from zakaz.engine_due import EngineReading
from zakaz.engine_due_outbox import EngineDueReceiptRow
from zakaz.fleet_store import _REGISTER, _REGISTER_PARTIAL
from zakaz.storage import ServiceMeta

sessions = outbox.sessions
NOW = outbox.NOW
READING = EngineReading("stels", "1c:one", "А001АА00", "1c:2026:1", 10_000, 40_001, interval_km=30_000)


@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize("change", ["expired", "replaced", "incomplete", "missing", "lock_wait", "boundary"])
async def test_revalidate_before_reserving_and_allow_fresh_retry(sessions, monkeypatch, both, change):
    stamp = NOW - timedelta(hours=26)
    async with sessions.begin() as session:
        session.add(ServiceMeta(key=_REGISTER, value=stamp.isoformat()))
    monkeypatch.setattr(engine_due_daily, "_collect_readings", AsyncMock(return_value=([READING], {}, None)))
    monkeypatch.setattr(gearbox_due, "load_gearbox_intervals", AsyncMock(return_value={}))
    digest = await engine_due_daily.collect_maintenance_digest(sessions, NOW, include_gearbox=both)
    assert len(digest.alerts) == (2 if both else 1)

    async with sessions.begin() as session:
        register = await session.get(ServiceMeta, _REGISTER)
        if change == "replaced":
            register.value = NOW.isoformat()
        elif change == "incomplete":
            session.add(ServiceMeta(key=_REGISTER_PARTIAL, value=NOW.isoformat()))
        elif change == "missing":
            await session.delete(register)

    # Simulate the bot identity check or a wait for another writer; no network or sleep.
    sending_at = NOW + timedelta(seconds=int(change == "expired"))
    elapsed = 0
    monkeypatch.setattr(engine_due_delivery, "monotonic", lambda: elapsed)
    lock = engine_due_delivery._lock_delivery

    async def delayed_lock(session):
        nonlocal elapsed
        await lock(session)
        if change == "lock_wait":
            elapsed += 1

    monkeypatch.setattr(engine_due_delivery, "_lock_delivery", delayed_lock)
    bot = outbox.Bot()
    options = {"request_id": "manual"} if both else {}
    result = await engine_due_delivery.deliver_digest(sessions, bot, 101, digest, sending_at, **options)
    if change == "boundary":
        assert result == "sent" and len(bot.calls) == 1
        return
    assert not bot.calls
    assert result == "unavailable"
    async with sessions.begin() as session:
        assert await session.scalar(select(EngineDueReceiptRow)) is None
        if partial := await session.get(ServiceMeta, _REGISTER_PARTIAL):
            await session.delete(partial)
        await session.merge(ServiceMeta(key=_REGISTER, value=NOW.isoformat()))

    fresh = await engine_due_daily.collect_maintenance_digest(sessions, sending_at, include_gearbox=both)
    assert await engine_due_delivery.deliver_digest(sessions, bot, 101, fresh, sending_at, **options) == "sent"
    assert await engine_due_delivery.deliver_digest(sessions, bot, 101, fresh, sending_at, **options) == "done"
    assert len(bot.calls) == 1
