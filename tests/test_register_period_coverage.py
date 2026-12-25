"""A complete native export is the only evidence for days with no unindexed orders."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, text
from test_fleet_sync import cache as cache
from test_order_register_seven import FIRST, SECOND, SELECTED, UNINDEXED, document, source

from zakaz.fleet_store import REGISTER_UNINDEXED_BY_DAY, HistoryStore, unindexed_in_period
from zakaz.fleet_sync import SyncStats
from zakaz.one_c_register import CompleteRegister, _parse_register
from zakaz.storage import FleetOrderRow, ServiceMeta

START = date(2025, 9, 15)
END = date(2025, 9, 16)
TIME = datetime(2026, 12, 23, 8, 15, tzinfo=UTC)


def _export(*extra, complete=True):
    return _parse_register(document(FIRST, SECOND, *extra), source(FIRST),
                           selected_columns=SELECTED, include_unindexed=complete)


async def _saved(store):
    async with store.sessions() as session:
        row = await session.get(ServiceMeta, REGISTER_UNINDEXED_BY_DAY)
        return row.value if row else None


@pytest.mark.parametrize("night", [False, True])
async def test_exact_document_days_survive_reopening_but_never_enter_index(cache, night):
    extra = [
        ["14.09.2025 23:59:59", "PRIVATE-A", "", "", "", "", ""],
        UNINDEXED,
        ["15.09.2025 23:59:59", UNINDEXED[1], "", "", "", "", ""],
        ["16.09.2025 00:00:00", "PRIVATE-C", "", "", "", "", ""],
        ["17.09.2025 00:00:00", "PRIVATE-D", "", "", "", "", ""],
    ]
    cache.reader.order_register.return_value = _export(*extra)
    if night:
        assert await cache._refresh_register(SyncStats(), 60)
    else:
        result = await cache.import_register_once()
        assert result["complete"] and result["unindexed"] == len(extra)
    store = HistoryStore(cache.store.sessions)
    stamp = await store.register_time(require_complete=True)
    raw = await _saved(store)
    assert json.loads(raw) == {
        "version": 1, "register_at": stamp.isoformat(), "total": 5,
        "days": {"2025-09-14": 1, "2025-09-15": 2, "2025-09-16": 1, "2025-09-17": 1},
    }
    assert unindexed_in_period(raw, stamp, START, END) == 3
    assert unindexed_in_period(raw, stamp.astimezone(), START, START) == 2
    assert unindexed_in_period(raw, stamp, date(2025, 1, 1), date(2025, 8, 31)) == 0
    async with store.sessions() as session:
        assert set(await session.scalars(select(FleetOrderRow.number))) == {FIRST[1], SECOND[1]}


async def test_verified_empty_is_not_legacy_filtered_or_missing_metadata(cache):
    cache.reader.order_register.return_value = _export()
    assert (await cache.import_register_once())["complete"]
    stamp = await cache.store.register_time(require_complete=True)
    raw = await _saved(cache.store)
    assert json.loads(raw)["days"] == {}
    assert unindexed_in_period(raw, stamp, START, END) == 0
    assert unindexed_in_period(raw, None, START, END) is None
    assert unindexed_in_period(raw, stamp + timedelta(seconds=1), START, END) is None
    assert unindexed_in_period(raw, stamp.replace(tzinfo=None), START, END) is None
    cache.reader.order_register.return_value = _export(UNINDEXED, complete=False)
    assert (await cache.import_register_once())["complete"]
    assert await _saved(cache.store) is None
    assert unindexed_in_period(None, stamp, START, END) is None


async def test_lost_order_is_not_approved_by_a_count_and_corrected_retry_works(cache):
    one, two, unknown = _export(UNINDEXED)
    cache.reader.order_register.return_value = CompleteRegister((one, two, unknown))
    assert (await cache.import_register_once())["complete"]
    stamp = await cache.store.register_time(require_complete=True)
    raw = await _saved(cache.store)
    cache.reader.order_register.return_value = CompleteRegister((one, replace(two, plate="")))
    result = await cache.import_register_once()
    assert not result["complete"] and result["stage"] == "unindexed_number"
    assert await _saved(cache.store) == raw and await cache.store.register_time(require_complete=True) == stamp
    cache.reader.order_register.return_value = CompleteRegister((one, unknown))
    cache.reader.history.side_effect = None
    cache.reader.history.return_value = (one,)
    assert (await cache.import_register_once())["complete"]
    new = await cache.store.register_time(require_complete=True)
    assert new > stamp
    assert unindexed_in_period(await _saved(cache.store), new, START, END) == 1


async def test_failed_counter_write_rolls_back_register_and_index(cache):
    cache.reader.order_register.return_value = _export(UNINDEXED)
    assert (await cache.import_register_once())["complete"]
    raw = await _saved(cache.store)
    stamp = await cache.store.register_time(require_complete=True)
    async with cache.store.sessions.begin() as s:
        await s.execute(text(f"""CREATE TRIGGER reject_counts BEFORE INSERT ON service_meta
            WHEN new.key='{REGISTER_UNINDEXED_BY_DAY}' BEGIN SELECT RAISE(ABORT, 'test'); END"""))
    first, second = _export()
    cache.reader.order_register.return_value = CompleteRegister((first, second, replace(second, number="added")))
    assert not (await cache.import_register_once())["complete"]
    assert await _saved(cache.store) == raw and await cache.store.register_time(require_complete=True) == stamp
    assert len(await cache.store.history(first.plate)) == 2
    async with cache.store.sessions.begin() as s:
        await s.execute(text("DROP TRIGGER reject_counts"))
    assert (await cache.import_register_once())["complete"]
    assert len(await cache.store.history(first.plate)) == 3
    assert json.loads(await _saved(cache.store))["total"] == 0


async def test_old_store_signature_works_without_inventing_coverage(cache, monkeypatch):
    original = cache.store.save_register

    async def legacy(orders, plates, *, started_at):
        return await original(orders, plates, started_at=started_at)

    monkeypatch.setattr(cache.store, "save_register", legacy)
    cache.reader.order_register.return_value = tuple(_export(UNINDEXED))
    assert (await cache.import_register_once())["complete"]
    assert await _saved(cache.store) is None


async def test_partial_or_older_attempt_cannot_publish_new_counts(cache):
    orders = tuple(_export())
    store = cache.store
    assert await store.save_register(orders, (), started_at=TIME, unindexed_by_day={START: 2})
    raw = await _saved(store)
    assert not await store.save_register(orders, (), started_at=TIME - timedelta(hours=1), unindexed_by_day={})
    assert await _saved(store) == raw
    later = TIME + timedelta(hours=1)
    assert not await store.save_register(orders, (), started_at=later, consistent=False, unindexed_by_day={})
    assert await _saved(store) == raw
    assert unindexed_in_period(raw, await store.register_time(require_complete=True), START, END) is None
    assert await store.save_register(orders, (), started_at=later, unindexed_by_day={END: 1})
    assert unindexed_in_period(await _saved(store), later, START, END) == 1
    assert unindexed_in_period(raw, later, START, END) is None


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"total": False}, {"total": 2}, {"days": []},
    {"days": {"2025-09-17": True}}, {"days": {"2025-09-99": 1}}, {"days": {"20250915": 1}},
    {"days": {"2025-09-15": 0}, "total": 0}, {"days": {"2025-09-15": -1}, "total": -1},
    {"register_at": "bad"}, {"extra": 0},
])
def test_corrupt_metadata_is_unknown_even_if_bad_day_is_outside_period(change):
    data = {"version": 1, "register_at": TIME.isoformat(), "total": 1, "days": {"2025-09-15": 1}}
    data.update(change)
    assert unindexed_in_period(json.dumps(data), TIME, START, END) is None


def test_damaged_and_duplicate_json_never_becomes_zero():
    for raw in ("", "[]", "null", "{", '{"version": 1, "register_at": "' + TIME.isoformat()
                + '", "total":0, "days":{"2025-09-15":1}, "days":{}}'):
        assert unindexed_in_period(raw, TIME, START, END) is None
