from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import test_fleet_sync as cache_fixtures
import test_maintenance_source as source_fixtures
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_maintenance_source import NOW, PLATE, SECOND, row

from zakaz.drivematics_store import DrivematicsBase, DrivematicsReadingRow, DrivematicsReportRow
from zakaz.fleet_store import HistoryStore
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.maintenance_review import (
    _index_orders,
    _needed_document,
    format_maintenance_review,
    load_maintenance_review,
    pending_maintenance_orders,
)
from zakaz.maintenance_source import load_maintenance_anchors
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.one_c_worker import OneCBackgroundDeferred
from zakaz.onec_snapshot import SnapshotLine
from zakaz.storage import CurrentFleetVehicleRow

sessions = source_fixtures.sessions
cache = cache_fixtures.cache


async def test_review_exposes_both_sources_and_preserves_input_values(sessions, tmp_path):
    vin = "ZZZAB21B2PE000503"
    source = row("26112080003", "20.11.2026 9:15:00", 180251)
    source.vin = vin
    async with sessions.begin() as s:
        s.add_all([source, row("20011200001", "12.01.0120 2:00:00", 138000, plate=SECOND)])
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reports.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(DrivematicsBase.metadata.create_all)
        reports = async_sessionmaker(engine)
        async with reports.begin() as s:
            s.add(DrivematicsReportRow(id=1, source_name="test.xlsx", content_sha256="0" * 64, exported_at=NOW))
            s.add(DrivematicsReadingRow(report_id=1, vin=vin, mileage_km=178001, number=PLATE))
        review = await load_maintenance_review(sessions, reports, now=NOW)
        assert len(review.lower_odometers) == 1
        item = review.lower_odometers[0]
        assert (item.plate, item.vin, item.odometer_km, item.order.number, item.order.mileage) == (
            PLATE, vin, 178001, "26112080003", 180251
        )
        assert "test.xlsx" in format_maintenance_review(review).splitlines()[1]
        assert len(review.anomalies) == 1 and review.anomalies[0].number == "20011200001"
    finally:
        await engine.dispose()


async def test_review_flags_sustained_growth_without_overwriting_1c(sessions):
    async with sessions.begin() as s:
        s.add_all([row("1", "25.11.2026 10:00:00", 100_000), row("2", "25.11.2026 11:00:00", 100_700)])
    review = await load_maintenance_review(sessions, None, now=NOW)
    [issue] = review.anomalies
    assert (issue.plate, issue.number, issue.mileage) == (PLATE, "2", 100_700)
    assert "скачок с 100000 км" in issue.issue
    assert (await _index_orders(sessions))[0][PLATE][0].order.mileage == 100_700


@pytest.mark.parametrize("moved", [False, True])
async def test_queue_selects_only_latest_unread_service_that_can_change_due_result(sessions, tmp_path, moved):
    active_vin, other_vin = "ZZZAB21B2PE000503", "ZZZAB21B3PE000504"
    former = "Х521КК000" if moved else PLATE
    rows = [
        row("1", "10.11.2026 11:00:00", 110000, reason="ТО ДВС"),
        row("2", "13.11.2026 11:00:00", 130000, works=[("ТО ДВС", 1)]),
        row("3", "24.11.2026 11:00:00", 140000, reason="ТО 140 000", plate=former),
        row("4", "24.11.2026 11:00:00", 140000, reason="ТО ДВС", plate=SECOND),
    ]
    for item in rows:
        item.vin = active_vin if item.plate != SECOND else other_vin
    if moved:
        await HistoryStore(sessions).replace_current_fleet((
            FleetVehicle("100", PLATE, vin=active_vin, registration_certificate="1234567890"),
            FleetVehicle("101", SECOND, vin=other_vin, registration_certificate="9999012346"),
        ), started_at=NOW)
    async with sessions.begin() as s:
        if not moved:
            s.add_all(CurrentFleetVehicleRow(code=code, registration=plate, model="", plate=plate)
                      for code, plate in (("100", PLATE), ("101", SECOND)))
        s.add_all(rows)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'queue-reports.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(DrivematicsBase.metadata.create_all)
        reports = async_sessionmaker(engine)
        async with reports.begin() as s:
            s.add(DrivematicsReportRow(id=1, source_name="test.xlsx", content_sha256="0" * 64, exported_at=NOW))
            s.add_all([DrivematicsReadingRow(report_id=1, vin=vin, mileage_km=141000, number=plate)
                       for vin, plate in ((active_vin, PLATE), (other_vin, SECOND))])
        [selected] = await pending_maintenance_orders(sessions, reports, now=NOW)
        assert (selected.plate, selected.number) == (former, "3")
        assert await pending_maintenance_orders(sessions, reports, now=NOW + timedelta(days=2)) == ()
    finally:
        await engine.dispose()



async def test_worker_spends_only_one_scheduled_pdf_slot_on_maintenance(cache, monkeypatch):
    stamp = (datetime.now(UTC) - timedelta(days=1)).strftime("%d.%m.%Y")
    priority, other, regular = (
        OrderCandidate(label, stamp, PLATE, 130000, reason="ТО ДВС")
        for label in ("TOP", "NEXT", "REGULAR")
    )
    await cache.store.save_history(PLATE, (priority, other, regular))
    priorities = AsyncMock(return_value=(priority, other))
    monkeypatch.setattr(cache, "_maintenance_pdf_candidates", priorities)

    stats = await cache.backfill_recent_pdfs(limit=1)
    assert stats.pdfs == 1
    assert [call.args[0] for call in cache.reader.prefetch_history_order.await_args_list] == [priority]
    assert (await cache.store.document(priority)) is not None
    assert (await cache.store.document(other)) is None


async def test_stale_printout_can_be_rechecked_once_within_existing_quota(cache):
    now = datetime.now(UTC)
    order = OrderCandidate("RECHECK", (now - timedelta(days=2)).strftime("%d.%m.%Y"), PLATE, 130000, reason="ТО")
    await cache.store.save_history(PLATE, (order,), started_at=now - timedelta(days=2))
    document = cache_fixtures.document(order)
    assert await cache.store.save_document(order, document, started_at=now - timedelta(days=1))
    await cache.store.save_history(PLATE, (order,), started_at=now)

    async def candidates(at):
        indexed, _ = await _index_orders(cache.store.sessions)
        item = _needed_document(indexed[PLATE], 141000, at)
        return (item.order,) if item else ()

    fresh = replace(document, snapshot=document.snapshot.model_copy(update={
        "source_identity_verified": True, "works": [SnapshotLine(name="ТО ДВС", quantity_actual=1)],
    }))
    cache.reader.prefetch_history_order.side_effect = [OneCBackgroundDeferred("night ended"), fresh]
    cache._maintenance_pdf_candidates = candidates
    with pytest.raises(OneCBackgroundDeferred):
        await cache.backfill_recent_pdfs(limit=1)
    assert not (await load_maintenance_anchors(cache.store.sessions))[PLATE].services
    restarted = CachedHistoryReader(cache.store, cache.reader)
    restarted._maintenance_pdf_candidates = candidates
    assert (await restarted.backfill_recent_pdfs(limit=1)).pdfs == 1
    assert (await restarted.backfill_recent_pdfs(limit=1)).pdfs == 0
    assert cache.reader.prefetch_history_order.await_count == 2
    anchors = (await load_maintenance_anchors(cache.store.sessions))[PLATE]
    assert anchors.services["engine"].mileage == 130000
