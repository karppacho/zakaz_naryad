"""Both overnight PDF consumers share the same 1C session, pause and recovery probe."""
import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_fleet_sync import DAY, PLATE, document, entries
from test_fleet_sync import cache as cache

from zakaz import fleet_sync
from zakaz.fleet_sync import CachedHistoryReader, SyncStats
from zakaz.maintenance import recent_pdf_loop
from zakaz.one_c_worker import HistoryOrderDocument, OneCBackgroundDeferred, OneCReadError


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        at = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    monkeypatch.setattr(fleet_sync, "datetime", Clock)
    return Clock


async def prepare(cache, count=10):
    await cache.store.save_history(PLATE, entries(count=count))
    await cache.store.set_sync_day(DAY, review_pdfs=True)
    cache.reader.prefetch_history_order = AsyncMock(side_effect=OneCReadError("private"))


async def review(cache, **kwargs):
    stats = SyncStats(index_complete=True, current_catalogue_complete=True)
    await cache._review_pdfs(stats, DAY, **kwargs)
    return stats


async def test_two_queues_stop_on_third_failure_then_one_probe_across_restart(cache, clock, caplog):
    await prepare(cache)
    read = cache.reader.prefetch_history_order
    assert (await cache.backfill_recent_pdfs(limit=2)).failures == 2
    assert (await review(cache)).failures == 1
    assert read.await_count == 3
    assert cache._pdf_attempts == 1
    assert await cache.store.pending_pdf_review(DAY)
    assert await cache.store.last_sync_day() == DAY

    restarted = CachedHistoryReader(cache.store, cache.reader)
    clock.at += timedelta(minutes=14, seconds=59)
    await asyncio.gather(review(restarted), restarted.backfill_recent_pdfs())
    assert read.await_count == 3
    assert restarted._pdf_attempts == 0
    assert await cache.store.pending_pdf_review(DAY)
    # A real interactive request remains available and does not reopen either queue.
    assert (await restarted.history_order_with_pdf(entries()[0])).pdf
    await review(restarted)
    assert read.await_count == 3

    clock.at += timedelta(seconds=1)
    await asyncio.gather(review(restarted), restarted.backfill_recent_pdfs())
    assert read.await_count == 4
    assert await cache.store.pending_pdf_review(DAY)
    assert "private" not in caplog.text

    clock.at += timedelta(minutes=15)
    read.side_effect = document
    assert (await restarted.backfill_recent_pdfs(limit=1)).pdfs == 1
    assert await restarted.store.pdf_pause_until() is None
    assert (await review(restarted)).pdfs > 0
    assert await restarted.store.pending_pdf_review(DAY)
    # The previously failed file is shielded for an hour. Empty because of the
    # retry timer is not the same as a completed review.
    restarted._pdf_retry_at.clear()
    assert (await review(restarted)).pdfs == 1
    assert not await restarted.store.pending_pdf_review(DAY)


async def test_limit_boundary_and_empty_retry_queue_cannot_clear_pause(cache, clock):
    await prepare(cache, count=3)
    assert (await review(cache, pdf_limit=3)).failures == 3
    assert await cache.store.pending_pdf_review(DAY)
    clock.at += timedelta(minutes=16)
    # The normal 1h per-document backoff must not hide the only possible probe.
    await review(cache, pdf_limit=3)
    assert cache.reader.prefetch_history_order.await_count == 3
    await cache.backfill_recent_pdfs()
    assert cache.reader.prefetch_history_order.await_count == 4
    assert await cache.store.pending_pdf_review(DAY)


async def test_only_consecutive_background_failures_count(cache, clock):
    await prepare(cache)
    read = cache.reader.prefetch_history_order
    fail = OneCReadError("read")
    read.side_effect = [fail, fail, document(entries(count=10)[2]), fail, fail,
                        OneCBackgroundDeferred("busy"), fail]
    assert (await cache.backfill_recent_pdfs()).pdfs == 1
    with pytest.raises(OneCBackgroundDeferred):
        await review(cache)
    assert await cache.store.pdf_pause_until() is None
    assert (await review(cache)).failures == 1
    assert await cache.store.pdf_pause_until() == clock.at + timedelta(minutes=15)
    assert read.await_count == 7


async def test_absent_printout_pauses_without_overwriting_saved_documents(cache, clock):
    await prepare(cache)
    order = entries(count=10)[0]
    await cache.store.save_document(order, document(order))
    read = cache.reader.prefetch_history_order
    read.side_effect = lambda o: HistoryOrderDocument(document(o).snapshot, None)
    stats = await review(cache)
    assert (stats.pdfs, stats.failures) == (0, 3)
    assert read.await_count == 3
    assert (await cache.store.document(order)).pdf
    assert await cache.store.pending_pdf_review(DAY)


async def test_restart_during_probe_does_not_repeat_it(cache, clock):
    await prepare(cache, count=3)
    await review(cache)
    clock.at += timedelta(minutes=15)
    read = cache.reader.prefetch_history_order
    read.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await review(cache)
    assert read.await_count == 4
    restarted = CachedHistoryReader(cache.store, cache.reader)
    await restarted.backfill_recent_pdfs()
    await review(restarted)
    assert read.await_count == 4
    assert await cache.store.pending_pdf_review(DAY)


async def test_recent_timer_waits_only_for_remaining_pause(cache, clock, monkeypatch):
    await prepare(cache)
    await cache.backfill_recent_pdfs()
    clock.at += timedelta(minutes=5)
    monkeypatch.setattr(cache, "night_pdfs_ready", lambda now: True)
    calls = []

    async def stop(delay):
        calls.append(delay)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await recent_pdf_loop(cache, sleep=stop)
    assert calls == [600]
    assert cache.reader.prefetch_history_order.await_count == 3


async def test_review_only_probe_uses_recent_slot_after_main_quota(cache, clock):
    rows = entries(count=3)
    old = clock.at - timedelta(days=9)
    await cache.store.save_history(PLATE, rows, started_at=old)
    for order in rows:
        assert await cache.store.save_document(order, document(order), started_at=old)
    await cache.store.set_sync_day(DAY, review_pdfs=True)
    read = cache.reader.prefetch_history_order
    read.side_effect = OneCReadError("read")
    assert (await review(cache, pdf_limit=3)).failures == 3
    clock.at += timedelta(minutes=15)
    read.side_effect = document
    assert (await cache.backfill_recent_pdfs()).pdfs == 1
    assert read.await_count == 4
    assert await cache.store.pdf_pause_until() is None
    await review(cache, pdf_limit=3)
    assert read.await_count == 4
    assert not await cache.store.pending_pdf_review(DAY)
