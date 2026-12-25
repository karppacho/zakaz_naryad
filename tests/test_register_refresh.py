"""The operator and nightly job share validation but not their completion markers."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from test_fleet_sync import DAY, OTHER, PLATE, document, entries
from test_fleet_sync import cache as cache

from zakaz.fleet_sync import (
    CachedHistoryReader,
    _night_budget,
    run_scheduled_sync,
    seconds_until_background_window,
)
from zakaz.one_c_worker import OneCBackgroundDeferred, OneCReadError


async def test_manual_refresh_reconciles_only_missing_plates_and_does_not_finish_the_night(cache):
    old = datetime.now(UTC) - timedelta(days=10)
    last = DAY - timedelta(days=10)
    one, two, three = entries(count=3)
    two = replace(two, date=two.date + " 12:00:00")
    moved = replace(two, plate=OTHER, vin="WVWZZZ1JZXW000001")
    await cache.store.save_register((one, replace(two, vin=moved.vin)), (PLATE,), started_at=old)
    await cache.store.set_sync_day(last)
    cache.reader.order_register.return_value = (one, moved, three)
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = (one, three)
    outcome = await cache.import_register_once()
    assert outcome["complete"] and outcome["indexed"] == 3
    assert outcome["missing_keys"] == outcome["checked_plates"] == 1
    assert outcome["plate_changes"] == 1
    assert await cache.store.history(PLATE) == (one, three)
    assert (await cache.store.history(OTHER))[0].vin == moved.vin
    assert (await cache.store.register_time(require_complete=True)).isoformat() == outcome["register_at"]
    assert await cache.store.last_sync_day() == last
    cache.reader.order_register.assert_awaited_once_with(probe=True)
    cache.reader.history.assert_awaited_once_with(PLATE, background=True, refresh=True, probe=True)
    cache.reader.current_fleet_vehicles.assert_not_awaited()
    cache.reader.prefetch_history_order.assert_not_awaited()


@pytest.mark.parametrize(("vin", "new_time"), [
    (None, "11:30:00"), ("WVWZZZ1JZXW000002", "11:30:00"), ("WVWZZZ1JZXW000001", "11:31:00"),
])
async def test_ambiguous_plate_change_cannot_retire_old_history(cache, vin, new_time):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two = entries(count=2)
    two = replace(two, date=two.date + " 11:30:00", vin="WVWZZZ1JZXW000001")
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    changed = replace(two, plate=OTHER, vin=vin, date=two.date[:11] + new_time)
    cache.reader.order_register.return_value = (one, changed)
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = (one,)
    assert not (await cache.sync_fleet(DAY, pdf_limit=0)).index_complete
    assert await cache.store.register_time(require_complete=True) == old
    assert (await cache.store.history(PLATE))[-1].vin == two.vin
    assert await cache.store.history(OTHER) is None


async def test_night_recheck_of_missing_order_does_not_replace_seven_column_values(cache):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two = entries(count=2)
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    cache.reader.order_register.return_value = (replace(one, vin="WVWZZZ1JZXW000001", reason="ТО ДВС"),)
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = (one,)
    assert (await cache.sync_fleet(DAY, pdf_limit=0)).index_complete
    (saved,) = await cache.store.history(PLATE)
    assert saved.vin == "WVWZZZ1JZXW000001" and saved.reason == "ТО ДВС"


@pytest.mark.parametrize("failure", ["missing", "different", "empty", "queue", "interrupt", "busy"])
async def test_unconfirmed_operator_read_never_replaces_the_confirmed_index(cache, failure):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two, three = entries(count=3)
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    await cache.store.save_document(two, document(two), started_at=old)
    cache.reader.order_register.return_value = () if failure == "empty" else (one, three)
    cache.reader.history.side_effect = {
        "missing": OneCReadError("sensitive source text"),
        "different": None, "empty": None, "queue": None,
        "interrupt": asyncio.CancelledError(), "busy": OneCBackgroundDeferred("occupied"),
    }[failure]
    cache.reader.history.return_value = (one, two, three)
    if failure == "queue":
        cache._fill_queue_busy = AsyncMock(side_effect=[False, True])
    if failure == "interrupt":
        with pytest.raises(asyncio.CancelledError):
            await cache.import_register_once()
    else:
        outcome = await cache.import_register_once()
        assert not outcome["complete"] and "sensitive" not in str(outcome)
        if failure in ("queue", "busy"):
            assert outcome["deferred"]
    if failure in ("empty", "queue"):
        cache.reader.history.assert_not_awaited()
    assert not cache._browser.locked() and not cache._bulk_scanning
    assert await cache.store.register_time(require_complete=True) == old
    assert await cache.store.history(PLATE) == (one, two)
    assert await cache.store.document(two) is not None
    assert await cache.store.last_sync_day() is None


async def test_night_checkpoint_survives_interrupted_pdf_and_restart(cache):
    await cache.store.scheduled_from(DAY)
    cache._prefetch = AsyncMock(side_effect=OneCBackgroundDeferred("end of window"))
    with pytest.raises(OneCBackgroundDeferred):
        await cache.sync_fleet(DAY)
    assert await cache.store.last_sync_day() == DAY
    assert await cache.store.register_time(require_complete=True)
    assert await cache.store.pending_pdf_review(DAY)
    restarted = CachedHistoryReader(cache.store, cache.reader)
    restarted._prefetch = AsyncMock()
    now = datetime.combine(DAY, time(22, 30), tzinfo=ZoneInfo("Europe/Moscow"))

    async def stop(_):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(restarted, clock=lambda: now, sleep=stop)
    assert restarted._prefetch.await_count > 0
    assert not await cache.store.pending_pdf_review(DAY)
    cache.reader.order_register.assert_awaited_once()


async def test_empty_export_cannot_erase_a_night_or_start_mass_history_search(cache):
    old = datetime.now(UTC) - timedelta(days=4)
    await cache.store.save_register(entries(), (PLATE,), started_at=old)
    cache.reader.order_register.return_value = ()
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = ()
    assert not (await cache.sync_fleet(DAY, pdf_limit=0)).index_complete
    cache.reader.history.assert_not_awaited()
    assert await cache.store.register_time(require_complete=True) == old
    assert await cache.store.history(PLATE) == entries()
    assert await cache.store.last_sync_day() is None


async def test_two_nights_read_once_each_after_explicit_daytime_import(cache, monkeypatch):
    from zakaz import fleet_sync

    zone = ZoneInfo("Europe/Moscow")
    now = datetime.combine(DAY, time(14), tzinfo=zone)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(fleet_sync, "datetime", Clock)
    monkeypatch.setattr(fleet_sync, "seconds_until_background_window", seconds_until_background_window)
    monkeypatch.setattr(fleet_sync, "_night_budget", _night_budget)
    await cache.store.scheduled_from(DAY - timedelta(days=10))
    assert (await cache.import_register_once())["complete"]
    assert await cache.store.last_sync_day() is None
    cache.reader.order_register.reset_mock()
    cache._prefetch = AsyncMock()

    async def stop(_):
        raise asyncio.CancelledError

    for offset, hour, reads in [(0, 21, 0), (0, 22, 1), (1, 1, 1), (1, 14, 1), (1, 22, 2)]:
        now = datetime.combine(DAY + timedelta(days=offset), time(hour), tzinfo=zone)
        with pytest.raises(asyncio.CancelledError):
            await run_scheduled_sync(cache, clock=lambda: now, sleep=stop)
        assert cache.reader.order_register.await_count == reads
        if reads:
            assert await cache.store.last_sync_day() == DAY + timedelta(days=reads - 1)
            assert (await cache.store.register_time(require_complete=True)).astimezone(zone).hour == 22


def exact_orders(count=3):
    return tuple(replace(o, number=f"{i:011}", date=o.date + " 09:30:01")
                 for i, o in enumerate(entries(count=count), 1))


async def test_display_hour_is_not_a_new_order_or_permission_to_delete_pdf(cache):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two, three = exact_orders()
    await cache.store.save_register((one, two, three), (PLATE,), started_at=old)
    await cache.store.save_document(one, document(one), started_at=old)

    def short(o):
        return replace(o, date=o.date.replace(" 09:", " 9:"))

    cache.reader.order_register.return_value = (short(one), two)
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = (one, short(two))
    result = await cache.import_register_once()
    assert result["complete"] and result["matched_hours"] == 2
    assert await cache.store.history(PLATE) == (one, two)
    assert await cache.store.document(one) is not None


@pytest.mark.parametrize("night", [True, False])
async def test_disputed_projection_needs_exact_positive_search_and_missing_order_cross_check(cache, night):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two, three = exact_orders()
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    cache.reader.order_register.return_value = (one, replace(three, reason="ТО ДВС"))
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = (one,)
    cache.reader.verify_register_order = AsyncMock(side_effect=[True, False])
    if night:
        assert (await cache.sync_fleet(DAY, pdf_limit=0)).index_complete
    else:
        result = await cache.import_register_once()
        assert result["complete"] and result["register_only"] == result["verified_rows"] == 1
        assert result["missing_cross_checks"] == 1
        assert all(o.number not in str(result) for o in (one, two, three))
    calls = cache.reader.verify_register_order.await_args_list
    assert [c.args for c in calls] == [(three,), (two,)]
    assert all(c.kwargs == ({} if night else {"probe": True}) for c in calls)
    assert await cache.store.history(PLATE) == (one, three)
    assert (await cache.store.history(PLATE))[1].reason == "ТО ДВС"


@pytest.mark.parametrize("failure", ["empty", "exists", "extra", "ambiguous", "queue", "interrupt", "date"])
async def test_number_lookup_cannot_resolve_contradictory_evidence_or_starve_the_queue(cache, failure):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two, three = exact_orders()
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    await cache.store.save_document(two, document(two), started_at=old)
    cache.reader.order_register.return_value = (one, three)
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = {
        "extra": (one, two, three), "date": (one, replace(three, date=three.date[:10])),
    }.get(failure, (one,))
    cache.reader.verify_register_order = AsyncMock(side_effect={
        "empty": [False], "exists": [True, True], "ambiguous": OneCReadError("private"),
        "interrupt": asyncio.CancelledError(),
    }.get(failure, [True, False]))
    if failure == "queue":
        cache._fill_queue_busy = AsyncMock(side_effect=[False, False, False, True])
    if failure == "interrupt":
        with pytest.raises(asyncio.CancelledError):
            await cache.import_register_once()
    else:
        result = await cache.import_register_once()
        assert not result["complete"] and "private" not in str(result)
        if failure == "queue":
            assert result["deferred"]
            cache.reader.verify_register_order.assert_not_awaited()
        if failure in ("date", "extra"):
            assert result["history_only"] == 1
    assert not cache._browser.locked() and not cache._bulk_scanning
    assert await cache.store.history(PLATE) == (one, two)
    assert await cache.store.document(two) is not None
    assert await cache.store.register_time(require_complete=True) == old


async def test_one_fresh_plate_read_can_resolve_a_stale_search_without_searching_every_order(cache):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two, three = exact_orders()
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    cache.reader.order_register.return_value = (one, three)
    cache.reader.history.side_effect = [(one,), (one, three)]
    result = await cache.import_register_once()
    assert result["complete"] and result["rechecked_plates"] == 1
    assert await cache.store.history(PLATE) == (one, three)


async def test_unindexed_number_is_not_a_deleted_order_even_when_plate_search_agrees(cache):
    old = datetime.now(UTC) - timedelta(days=4)
    one, two, three = exact_orders()
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    await cache.store.save_document(two, document(two), started_at=old)
    cache.reader.order_register.return_value = (one, replace(two, plate=""), three)
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = (one, three)
    outcome = await cache.import_register_once()
    assert not outcome["complete"] and outcome["stage"] == "unindexed_number"
    assert outcome["unindexed"] == 1 and outcome["indexed"] == 2
    cache.reader.history.assert_not_awaited()
    assert await cache.store.register_time(require_complete=True) == old
    assert await cache.store.history(PLATE) == (one, two)
    assert await cache.store.document(two) is not None


async def test_excessive_number_fallback_does_not_scan_an_entire_fleet(cache):
    one, *many = exact_orders(count=28)
    old = datetime.now(UTC) - timedelta(days=4)
    await cache.store.save_register((one,), (PLATE,), started_at=old)
    cache.reader.order_register.return_value = tuple(many)
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = ()
    result = await cache.import_register_once()
    assert not result["complete"] and result["stage"] == "number_limit"
    assert await cache.store.register_time(require_complete=True) == old
