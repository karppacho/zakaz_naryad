"""One simulated night: the scheduler and the independent archive loop share one reader."""

import asyncio
import logging
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock

import pytest
from test_fleet_sync import DAY, PLATE, document, entries
from test_fleet_sync import cache as cache
from test_local_bot_launch import local_kit as local_kit
from test_pick_catalog_sync import result

from zakaz import fleet_sync
from zakaz.maintenance import recent_pdf_loop
from zakaz.one_c_worker import OneCReadError, OneCUnavailableError

START = datetime.combine(DAY, time(22), tzinfo=fleet_sync._MOSCOW)


async def stop(_):
    raise asyncio.CancelledError


async def run_batch(reader, now=START):
    with pytest.raises(asyncio.CancelledError):
        await recent_pdf_loop(reader, sleep=stop, clock=lambda: now)


async def run_night(reader, reconcile=None, now=START):
    with pytest.raises(asyncio.CancelledError):
        await fleet_sync.run_scheduled_sync(reader, sleep=stop, clock=lambda: now, reconcile=reconcile)


@pytest.mark.parametrize("failure", [None, "bad_columns", "unavailable"])
async def test_two_pdf_paths_wait_for_night_index_and_catalogues(cache, caplog, failure, local_kit):
    caplog.set_level(logging.INFO, logger="zakaz.fleet_sync")
    old = START - timedelta(days=1)
    await cache.store.scheduled_from(DAY)
    await cache.store.save_register(entries(), (PLATE,), started_at=old)
    await cache.store.set_sync_day(DAY - timedelta(days=1))
    events = []
    worker = cache.reader
    cache.pick_catalogs_enabled = True

    async def fleet(*, base="Alpha"):
        events.append(base)
        return worker.current_fleet_vehicles.return_value

    async def register():
        events.append("register")
        if failure:
            error_type = OneCUnavailableError if failure == "unavailable" else OneCReadError
            error = error_type("PRIVATE_EXCEPTION")
            error.register_stage = "columns" if failure == "bad_columns" else "PRIVATE_STAGE"
            raise error
        return entries()

    async def reconcile(*_):
        events.append("reconcile")
        # A committed index by itself must not release the second PDF loop too early.
        await run_batch(cache)

    async def pick(kind):
        events.append(kind)
        return result(kind)

    def pdf(order):
        events.append("pdf")
        return document(order)

    worker.current_fleet_vehicles.side_effect = fleet
    worker.order_register.side_effect = register
    worker.pick_catalog = AsyncMock(side_effect=pick)
    worker.prefetch_history_order.side_effect = pdf
    await run_batch(cache)
    await run_night(cache, reconcile)
    expected = ["Alpha", "register", "Beta", "Gamma", "reconcile", "works", "materials"]
    assert events[:len(expected)] == expected
    assert "PRIVATE" not in caplog.text
    if failure:
        await run_batch(cache)
        assert events == expected
        assert cache._pdf_attempts == 0
        assert await cache.store.register_time(require_complete=True) == old
        assert await cache.store.last_sync_day() == old.date()
        stage = "columns" if failure == "bad_columns" else "export"
        console = local_kit.run.SafeConsoleFormatter(())
        output = [console.format(record) for record in caplog.records]
        assert any(f"register not confirmed: stage={stage} " in line for line in output)
        assert not any("PRIVATE" in line for line in output)
        if failure == "bad_columns":
            await run_night(cache)
            worker.order_register.assert_awaited_once()
            assert cache._register_retry_at > fleet_sync.monotonic()
            cache._register_retry_at = 0
        failure = None
        await run_night(cache, reconcile)
        assert events[len(expected):len(expected) + 2] == ["register", "reconcile"]
    assert events.count("pdf") == len(entries())
    assert await cache.store.last_sync_day() == DAY
    assert not await cache.store.pending_pdf_review(DAY)

    # A new reader must restore readiness from BOTH snapshots without another export.
    restarted = fleet_sync.CachedHistoryReader(cache.store, worker, pick_catalogs_enabled=True)
    restarted.backfill_recent_pdfs = AsyncMock(return_value=fleet_sync.SyncStats())
    later = START + timedelta(hours=3)
    await run_batch(restarted, later)
    restarted.backfill_recent_pdfs.assert_not_awaited()
    reads = worker.order_register.await_count
    await run_night(restarted, now=later)
    await run_batch(restarted, later)
    restarted.backfill_recent_pdfs.assert_awaited_once_with(limit=5)
    assert worker.order_register.await_count == reads
    await run_batch(restarted, START + timedelta(days=1))
    assert restarted.backfill_recent_pdfs.await_count == 1


async def test_completed_day_with_stale_register_repairs_it_before_opening_archive(cache):
    await cache.store.scheduled_from(DAY)
    await cache.store.set_sync_day(DAY)
    await cache.store.save_register(entries(), (PLATE,), started_at=START - timedelta(minutes=1))
    cache.reader.order_register.side_effect = OneCReadError("reject stale marker")
    await run_night(cache)
    await run_batch(cache)
    cache.reader.prefetch_history_order.assert_not_awaited()
    cache.reader.order_register.assert_awaited_once()

    cache.reader.order_register.side_effect = None
    restarted = fleet_sync.CachedHistoryReader(cache.store, cache.reader)
    await run_night(restarted)
    assert await cache.store.register_time(require_complete=True) >= await cache.store.current_fleet_time()
    assert cache.reader.order_register.await_count == 2
    await run_batch(restarted)
    assert cache.reader.prefetch_history_order.await_count == 5


@pytest.mark.parametrize("cutoff", ["extras", "budget"])
async def test_end_of_window_or_budget_leaves_pdf_review_pending(cache, monkeypatch, cutoff):
    await cache.store.scheduled_from(DAY)

    async def close_window(*_):
        monkeypatch.setattr(fleet_sync, "seconds_until_background_window", lambda now=None: 3600)

    if cutoff == "extras":
        await run_night(cache, close_window)
    else:
        await cache.sync_fleet(DAY, pdf_seconds=0)
    assert await cache.store.last_sync_day() == DAY
    assert await cache.store.pending_pdf_review(DAY)
    cache.reader.prefetch_history_order.assert_not_awaited()


async def test_unconfirmed_fleet_does_not_spend_pdf_budget(cache):
    cache.reader.current_fleet_vehicles.side_effect = OneCReadError("not a verified list")
    stats = await cache.sync_fleet(DAY)
    assert stats.index_complete and not stats.current_catalogue_complete
    assert not stats.pdfs and cache._pdf_attempts == 0
    cache.reader.prefetch_history_order.assert_not_awaited()
