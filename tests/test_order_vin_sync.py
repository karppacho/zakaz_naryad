"""Exercise automatic replay of an official export and recovery of pre-VIN documents."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.catalog import HistoryEntry, HistorySnapshot
from zakaz.fleet_store import HistoryStore
from zakaz.one_c_search import OrderCandidate
from zakaz.order_vin_sync import backfill_cached_order_vins, order_vin_sync_loop
from zakaz.storage import Base, FleetOrderRow

PLATE = "А123ВС00"
VIN = "XTA219010B0001234"
ORDER = OrderCandidate("00606", "05.11.2026 08:45:30", PLATE)


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vin.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield HistoryStore(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


def exported(order, vin):
    entry = HistoryEntry(document_date=order.date, number=order.number, plate=order.plate, model="",
                         vin=vin, mileage=None, reason="", repair_types="", completed_at="", display_reference="")
    return HistorySnapshot(source_sha256="test", entries=[entry])


async def test_watcher_imports_changed_file_and_retries_after_register_refresh(store, tmp_path, monkeypatch):
    import zakaz.order_vin_import as importer

    source = tmp_path / "history.json"
    source.write_text(exported(ORDER, VIN).model_dump_json(), encoding="utf-8")
    called = AsyncMock(wraps=importer.import_order_vins)
    monkeypatch.setattr(importer, "import_order_vins", called)
    now = datetime.now(UTC)
    next_order = OrderCandidate("00607", ORDER.date, PLATE)
    steps = 0

    async def advance(delay):
        nonlocal steps
        assert delay == 900
        steps += 1
        if steps == 1:
            assert called.await_count == 1  # The export arrived before the orders.
            await store.save_register((ORDER, next_order), (PLATE,), started_at=now)
        elif steps == 2:
            assert {o.number: o.vin for o in await store.history(PLATE)} == {ORDER.number: VIN, next_order.number: None}
        elif steps == 3:
            assert called.await_count == 2  # Same file and register were left alone.
            source.write_text(exported(next_order, "XWEHN512BK0001234").model_dump_json() + "\n", encoding="utf-8")
        else:
            assert called.await_count == 3
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await order_vin_sync_loop(store, source, sleep=advance)
    assert {o.number: o.vin for o in await store.history(PLATE)}[next_order.number] == "XWEHN512BK0001234"


async def test_legacy_pdf_checked_even_after_register_wrote_a_vin(store):
    from test_fleet_store import form_with_vin

    now = datetime.now(UTC)
    await store.save_history(PLATE, (ORDER,), started_at=now - timedelta(minutes=1))
    doc = form_with_vin(ORDER, VIN)
    async with store.sessions.begin() as session:
        await session.execute(update(FleetOrderRow).values(
            snapshot=doc.snapshot.model_dump(mode="json"), pdf=doc.pdf, document_at=now, vin="XWEHN512BK0001234"))
    assert not (await backfill_cached_order_vins(store, keys=[])).checked
    status = await backfill_cached_order_vins(store, keys=[(ORDER.plate, ORDER.number, ORDER.date)])
    assert status.checked == status.conflicts == 1 and status.added == 0
    async with store.sessions() as session:
        row = (await session.execute(select(FleetOrderRow.vin, FleetOrderRow.vin_conflict, FleetOrderRow.snapshot))).one()
    assert row.vin is None and row.vin_conflict and row.snapshot["_vin_pdf_checked_at"] == now.isoformat()
    assert not (await backfill_cached_order_vins(store)).checked
