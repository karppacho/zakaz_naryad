"""Verify Alpha selection-list scheduling without a live 1C session."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from test_fleet_store import store as store

from zakaz import fleet_sync
from zakaz.catalog_store import CatalogStore
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCBackgroundDeferred, OneCReadError

NIGHT_START = datetime(2026, 12, 21, 19, tzinfo=UTC)
KINDS = ("works", "materials")


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=NIGHT_START + timedelta(minutes=15))

    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz)

    monkeypatch.setattr(fleet_sync, "datetime", TestClock)
    return clock


def result(kind, *, expected_count=1):
    return SimpleNamespace(rows=((f"new {kind}", "code", "article"),), expected_count=expected_count, source="xlsx")


@pytest.mark.parametrize("failed_kind", KINDS)
async def test_night_catalogues_restore_only_failed_list(store, clock, caplog, failed_kind):
    caplog.set_level(logging.INFO, logger="zakaz.fleet_sync")
    catalog = CatalogStore(store.sessions)
    previous = await catalog.replace_verified_list(
        failed_kind, ((f"old {failed_kind}", "old", ""),), expected_count=1, started_at=NIGHT_START - timedelta(days=1),
    )
    events = []
    ready = False

    async def fleet(*, base="Alpha"):
        events.append(base)
        if base == "Beta":
            raise OneCReadError("vehicle export failure")
        return (FleetVehicle("001", "А101АА77", f"{base} model", "0000000001"),)

    async def reconcile(history, cutoff):
        events.append("reconcile")
        assert history is store
        assert cutoff == NIGHT_START

    async def pick(kind):
        events.append(kind)
        if kind == failed_kind and not ready:
            if kind == "works":
                error = OneCReadError("internal detail to omit from log")
                error.catalog_stage = "parse"
                raise error
            return result(kind, expected_count=2)
        return result(kind)

    worker = SimpleNamespace(fleet_excel_enabled=False, current_fleet_vehicles=AsyncMock(side_effect=fleet),
                             pick_catalog=pick)
    reader = fleet_sync.CachedHistoryReader(store, worker, pick_catalogs_enabled=True)
    assert (await fleet_sync._night_catalogues(reader, NIGHT_START, reconcile)).current_catalogue_complete
    assert events == ["Alpha", "Beta", "Gamma", "reconcile", *KINDS]
    assert await store.current_fleet_time(base="Alpha") == clock.now
    assert await store.current_fleet_time(base="Beta") is None
    assert await store.current_fleet_time(base="Gamma") == clock.now
    assert await catalog.status(failed_kind) == previous
    snapshot = await (catalog.works() if failed_kind == "works" else catalog.materials())
    assert [item.name for item in snapshot.items] == [f"old {failed_kind}"]
    successful_kind = next(kind for kind in KINDS if kind != failed_kind)
    confirmed = await catalog.status(successful_kind)
    assert confirmed.complete and confirmed.origin == "list" and confirmed.imported_at == clock.now
    assert "internal detail to omit from log" not in caplog.text
    stage = "parse" if failed_kind == "works" else "store"
    assert f"1C fleet Alpha selection catalogue {failed_kind} not confirmed: stage={stage}" in caplog.text
    assert f"1C fleet Alpha selection catalogue {successful_kind} confirmed: 1 rows" in caplog.text

    ready = True
    events.clear()
    clock.now += timedelta(minutes=5)
    restarted = fleet_sync.CachedHistoryReader(store, worker, pick_catalogs_enabled=True)
    assert (await fleet_sync._night_catalogues(restarted, NIGHT_START, reconcile)).current_catalogue_complete
    assert events == ["Beta", "reconcile", failed_kind]
    assert await catalog.status(successful_kind) == confirmed
    verified = await catalog.status(failed_kind)
    assert verified.complete and verified.origin == "list" and verified.imported_at == clock.now
    snapshot = await (catalog.works() if failed_kind == "works" else catalog.materials())
    assert [item.name for item in snapshot.items] == [f"new {failed_kind}"]


@pytest.mark.parametrize("at", [NIGHT_START - timedelta(seconds=1), NIGHT_START + timedelta(hours=5)])
async def test_scheduled_catalogues_cannot_read_in_daylight(store, clock, at):
    clock.now = at
    pick = AsyncMock()
    reader = fleet_sync.CachedHistoryReader(store, SimpleNamespace(pick_catalog=pick), pick_catalogs_enabled=True)
    with pytest.raises(OneCBackgroundDeferred):
        await reader.ensure_pick_catalogs(cutoff=NIGHT_START)
    pick.assert_not_awaited()


async def test_queue_is_rechecked_between_lists(store, clock):
    busy = False

    async def queue_busy():
        return busy

    async def pick_works(kind):
        nonlocal busy
        # A fill can queue while the first export is in flight.
        busy = True
        assert reader._bulk_scanning
        return result(kind)

    pick = AsyncMock(side_effect=pick_works)
    reader = fleet_sync.CachedHistoryReader(
        store, SimpleNamespace(pick_catalog=pick), fill_queue_busy=queue_busy, pick_catalogs_enabled=True,
    )
    with pytest.raises(OneCBackgroundDeferred):
        await reader.ensure_pick_catalogs(cutoff=NIGHT_START)
    assert pick.await_args_list == [call("works")]
    assert not reader._bulk_scanning
    assert not reader._browser.locked()
    catalog = CatalogStore(store.sessions)
    assert (await catalog.status("works")).imported_at == clock.now
    assert await catalog.status("materials") is None


@pytest.mark.parametrize("reason", ["contract", "fill", "window"])
async def test_optional_pick_deferral_happens_after_index_and_preserves_it(store, clock, reason):
    busy = False

    async def queue_busy():
        return busy

    async def pick_catalog(_):
        nonlocal busy
        if reason == "fill":
            busy = True
        if reason == "window":
            clock.now = NIGHT_START + timedelta(hours=5)
        raise OneCBackgroundDeferred("unavailable for this selection read")

    worker = SimpleNamespace(
        fleet_excel_enabled=False, pick_catalog=AsyncMock(side_effect=pick_catalog),
        current_fleet_vehicles=AsyncMock(return_value=(FleetVehicle("001", "А101АА77", "test", "0000000001"),)),
    )
    cached = fleet_sync.CachedHistoryReader(store, worker, pick_catalogs_enabled=True, fill_queue_busy=queue_busy)
    target = NIGHT_START.astimezone(fleet_sync._MOSCOW).date()
    await store.scheduled_from(target)
    index = AsyncMock(return_value=fleet_sync.SyncStats())
    cached.sync_fleet = index

    async def stop(_):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await fleet_sync.run_scheduled_sync(cached, clock=lambda: clock.now, sleep=stop)

    worker.pick_catalog.assert_awaited_once_with("works")
    index.assert_awaited_once_with(target, catalogue_confirmed=True, defer_pdfs=True)
    assert not cached.night_pdfs_ready(clock.now)


async def test_scheduled_catalogue_uses_safe_fallback_for_unexpected_stage(store, clock, caplog):
    caplog.set_level(logging.INFO, logger="zakaz.fleet_sync")
    error = OneCReadError("private message")
    error.catalog_stage = "private path"
    worker = SimpleNamespace(pick_catalog=AsyncMock(side_effect=[error, result("materials")]))
    reader = fleet_sync.CachedHistoryReader(store, worker, pick_catalogs_enabled=True)

    await reader.ensure_pick_catalogs(cutoff=NIGHT_START)

    assert "stage=read (OneCReadError)" in caplog.text
    assert "private" not in caplog.text


async def test_explicit_probe_shares_browser_and_queue_but_never_imports(store, clock):
    clock.now = NIGHT_START + timedelta(hours=6)
    preview = result("works")
    pick = AsyncMock(return_value=preview)
    fill_queue_busy = AsyncMock(return_value=True)
    reader = fleet_sync.CachedHistoryReader(
        store, SimpleNamespace(pick_catalog=pick), fill_queue_busy=fill_queue_busy,
    )
    catalog = CatalogStore(store.sessions)
    previous = await catalog.replace_verified_list(
        "works", (("old work", "old", ""),), expected_count=1, started_at=NIGHT_START,
    )

    with pytest.raises(OneCBackgroundDeferred):
        await reader.probe_pick_catalog("works")
    fill_queue_busy.return_value = False
    async with reader._browser:
        with pytest.raises(OneCBackgroundDeferred):
            await reader.probe_pick_catalog("works")
    pick.assert_not_awaited()

    assert await reader.probe_pick_catalog("works") is preview
    pick.assert_awaited_once_with("works", probe=True)
    assert await catalog.status("works") == previous
    assert [item.name for item in (await catalog.works()).items] == ["old work"]
    assert await catalog.status("materials") is None
