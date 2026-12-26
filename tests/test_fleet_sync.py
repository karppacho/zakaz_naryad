"""Exercise the overnight job and its shared reader without network or real fleet data."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_service import service, stored_draft  # noqa: F401

from zakaz.fill_jobs import FillJobStore
from zakaz.fleet_store import HistoryStore
from zakaz.fleet_sync import (
    CachedHistoryReader,
    SyncStats,
    _last_due_day,
    _night_budget,
    pdf_date_window,
    run_scheduled_sync,
    seconds_until_background_window,
)
from zakaz.maintenance import recent_pdf_loop
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.one_c_worker import (
    HistoryOrderDocument,
    OneCBackgroundDeferred,
    OneCReadError,
    OneCUnavailableError,
)
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument, SnapshotLine
from zakaz.order_vin_queue import latest_old_orders_without_vin
from zakaz.storage import Base, FleetOrderRow, FleetVehicleRow, ServiceMeta

PLATE = "А123ВС00"
OTHER = "М123КМ00"
DAY = _last_due_day(datetime.now(UTC), ZoneInfo("Europe/Moscow"))


async def test_background_loop_resumes_after_storage_recovers_and_slows_when_complete():
    reader = SimpleNamespace(night_pdfs_ready=lambda _: True, backfill_recent_pdfs=AsyncMock(side_effect=[
        OneCUnavailableError("Мало места"), SyncStats(orders=7, pdfs=5), SyncStats(),
    ]))
    delays = []

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await recent_pdf_loop(reader, sleep=sleep, clock=lambda: datetime.fromisoformat("2026-11-19T22:01:00+03:00"))
    assert delays == [300, 10, 900]
    assert all(call.kwargs == {"limit": 5} for call in reader.backfill_recent_pdfs.await_args_list)


def entries(plate=PLATE, count=7):
    start = datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=28)
    return tuple(OrderCandidate(f"TEST-{i}", (start + timedelta(days=i)).strftime("%d.%m.%Y"), plate, mileage=i * 1000)
                 for i in range(count, 0, -1))


@pytest.mark.parametrize(("at", "seconds"), [
    ("2026-11-19T18:59:59+00:00", 1),
    ("2026-11-19T19:00:00+00:00", 0),
    ("2026-11-19T23:59:59+00:00", 0),
    ("2026-11-20T00:00:00+00:00", 19 * 3600),
])
def test_evening_pdf_window_uses_moscow_time(at, seconds):
    assert seconds_until_background_window(datetime.fromisoformat(at)) == seconds


@pytest.mark.parametrize(("at", "remaining"), [
    ("2026-12-15T18:59:59+00:00", 0),
    ("2026-12-15T19:00:00+00:00", 5 * 3600),
    ("2026-12-15T23:59:59+00:00", 1),
    ("2026-12-16T00:00:00+00:00", 0),
])
def test_remaining_night_budget_in_moscow(monkeypatch, at, remaining):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(at).astimezone(tz)

    monkeypatch.setattr("zakaz.fleet_sync.datetime", Clock)
    assert _night_budget() == remaining


async def test_daytime_restart_waits_for_evening_before_reading_archive():
    reader = SimpleNamespace(night_pdfs_ready=lambda _: True, backfill_recent_pdfs=AsyncMock(return_value=SyncStats()))
    before = datetime.fromisoformat("2026-11-19T21:59:58+03:00")
    times = iter((before, before + timedelta(seconds=2)))
    waits = []

    async def sleep(delay):
        waits.append((delay, reader.backfill_recent_pdfs.await_count))
        if len(waits) == 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await recent_pdf_loop(reader, sleep=sleep, clock=lambda: next(times))
    assert waits == [(2, 0), (900, 1)]


async def test_scheduled_pdf_waiting_for_browser_rechecks_end_of_window(cache, monkeypatch):
    order = entries(count=1)[0]
    await cache.store.save_history(PLATE, (order,))
    stats = SyncStats()
    async with cache._browser:
        waiting = asyncio.create_task(cache._prefetch(order, stats))
        await asyncio.sleep(0)
        assert not waiting.done()
        monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window", lambda: 3600)
    await waiting
    assert stats.pdfs == 0
    cache.reader.prefetch_history_order.assert_not_awaited()


async def test_daytime_fleet_read_is_deferred_but_one_vehicle_remains_available(cache, monkeypatch):
    monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window", lambda now=None: 3600)
    with pytest.raises(OneCBackgroundDeferred):
        await cache.sync_fleet(DAY)
    with pytest.raises(OneCBackgroundDeferred):
        await cache.check_vehicle_directory()
    cache.reader.current_fleet_vehicles.assert_not_awaited()
    cache.reader.fleet_vehicles.assert_not_awaited()
    cache.reader.order_register.assert_not_awaited()
    cache.reader.prefetch_history_order.assert_not_awaited()
    assert await cache.history(PLATE)
    cache.reader.history.assert_awaited_once_with(PLATE)


async def test_contract_deferral_does_not_spend_the_scheduled_pdf_budget(cache):
    prefetch = cache.reader.prefetch_history_order
    produce = prefetch.side_effect
    prefetch.side_effect = OneCBackgroundDeferred("test deferral")
    with pytest.raises(OneCBackgroundDeferred):
        await cache.sync_fleet(DAY, pdf_limit=1)

    prefetch.side_effect = produce
    assert (await cache.sync_fleet(DAY, pdf_limit=1)).pdfs == 1
    assert prefetch.await_count == 2


async def test_contract_deferral_from_catalogue_keeps_snapshot_and_releases_interactive_reader(cache):
    assert await cache.ensure_current_fleet()
    stamp = await cache.store.current_fleet_time()
    cache.reader.current_fleet_vehicles.side_effect = OneCBackgroundDeferred("test deferral")

    with pytest.raises(OneCBackgroundDeferred):
        await cache.ensure_current_fleet(cutoff=stamp + timedelta(seconds=1))

    assert await cache.store.current_fleet_time() == stamp
    await cache.read_current(PLATE)
    cache.reader.read_current.assert_awaited_once_with(PLATE)


def document(order):
    pytest.importorskip("pypdf")
    from test_one_c_pdf import printed_form

    pdf = printed_form(f"ЗАКАЗ-НАРЯД № {order.number} от {order.date}", f"Гос. №: {order.plate}")
    snapshot = OneCSnapshot(document=SnapshotDocument(number=order.number, date=order.date),
                            plate=order.plate, vehicle_display=order.plate, mileage=order.mileage)
    return HistoryOrderDocument(snapshot, pdf)


@pytest.fixture
async def cache(tmp_path, monkeypatch):
    monkeypatch.setattr("zakaz.fleet_sync._night_budget", lambda: 3600)
    monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window",
                        lambda now=None: 0 if now is None else seconds_until_background_window(now))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cache.db'}")
    async with engine.begin() as con:
        await con.run_sync(Base.metadata.create_all)
    read_pdf = AsyncMock(side_effect=document)
    source = SimpleNamespace(
        fleet_excel_enabled=False,
        current_fleet_vehicles=AsyncMock(return_value=(
            FleetVehicle("a", PLATE, registration_certificate="9999012345"),
            FleetVehicle("b", OTHER, registration_certificate="9999012346"),
        )),
        fleet_vehicles=AsyncMock(return_value=(FleetVehicle("a", PLATE), FleetVehicle("b", OTHER),
                                                FleetVehicle("c", "Трактор 47"))),
        history=AsyncMock(side_effect=entries), order_register=AsyncMock(return_value=entries()),
        search_plates=AsyncMock(return_value=(PLATE,)),
        history_order_with_pdf=read_pdf, prefetch_history_order=read_pdf, read_current=AsyncMock(),
    )
    try:
        store = HistoryStore(async_sessionmaker(engine))
        store.require_pdf_space = AsyncMock()
        yield CachedHistoryReader(store, source)
    finally:
        await engine.dispose()


async def test_unseen_history_reads_through_and_selected_document_is_available_offline(cache):
    assert not await cache.history_time(PLATE)
    rows = await cache.history(PLATE)
    assert rows == entries() and await cache.history_time(PLATE)
    first = rows[0]
    pdf = await cache.history_order_with_pdf(first)
    stamp = await cache.document_time(first)
    assert stamp and pdf.checked_at == stamp and pdf.pdf.startswith(b"%PDF-")
    cache.reader.history.side_effect = cache.reader.history_order_with_pdf.side_effect = AssertionError("offline")
    assert await cache.history(PLATE) == rows
    restored = await cache.history_order_with_pdf(first)
    assert restored.pdf == pdf.pdf and restored.checked_at == stamp
    saved, checked = await cache.history_with_time(PLATE)
    assert saved == rows and checked == await cache.history_time(PLATE)
    assert await cache.document_time(first) == stamp


async def test_catalogue_search_and_live_fallback_for_new_vehicle(cache):
    assert await cache.search_plates("123") == (PLATE,)
    await cache.ensure_current_fleet()
    await cache.store.save_register((), (PLATE, OTHER), started_at=datetime.now(UTC))
    assert await cache.search_plates("123") == (PLATE, OTHER)
    cache.reader.search_plates.return_value = ("К777АА00",)
    assert await cache.search_plates("777") == ("К777АА00",)
    assert cache.reader.search_plates.await_count == 2
    await cache.store.save_history(OTHER, ())
    assert await cache.history(OTHER) == ()
    cache.reader.history.assert_not_awaited()


async def test_unavailable_pdf_is_not_recorded_as_cached_or_as_an_empty_order(cache):
    first, *_ = await cache.history(PLATE)
    verified = document(first)
    cache.reader.history_order_with_pdf.side_effect = [replace(verified, pdf=None), verified]
    assert (await cache.history_order_with_pdf(first)).pdf is None
    assert await cache.document_time(first) is None
    assert await cache.history_order_with_pdf(first) == verified


async def test_vehicle_pilot_prefetches_exactly_latest_five_and_is_idempotent(cache):
    stats = await cache.sync_vehicle(PLATE)
    assert (stats.orders, stats.pdfs, stats.failures) == (7, 5, 0)
    assert [c.args[0] for c in cache.reader.history_order_with_pdf.await_args_list] == list(entries()[:5])
    assert (await cache.sync_vehicle(PLATE)).pdfs == 0
    assert cache.reader.history_order_with_pdf.await_count == 5


async def test_full_source_refresh_handles_header_changes_backdating_and_hidden_card_changes(cache):
    old = datetime.now(UTC) - timedelta(days=8)
    rows = entries()
    await cache.store.save_history(PLATE, rows, started_at=old)
    for order in rows:
        await cache.store.save_document(order, document(order), started_at=old)
    changed = replace(rows[0], reason="Другая причина")
    backdated = OrderCandidate("HIST-OLD", "10.01.2021", PLATE)
    cache.reader.order_register.return_value = (changed, *rows[1:], backdated)
    stats = await cache.sync_fleet(DAY)
    assert stats.index_complete and not stats.failures and stats.pdfs == 7 and stats.vehicles == 2
    assert await cache.store.last_sync_day() == DAY
    current = await cache.history(PLATE)
    assert current[0].reason == changed.reason and current[-1] == backdated
    assert await cache.document_time(rows[0]) is None
    assert await cache.document_time(rows[-1]) > old
    assert await cache.store.search_plates("123") == (PLATE, OTHER)
    assert await cache.history(OTHER) == ()
    assert (await cache.sync_fleet(DAY)).pdfs == 0
    cache.reader.current_fleet_vehicles.assert_awaited_once()
    cache.reader.fleet_vehicles.assert_not_awaited()
    cache.reader.history.assert_not_awaited()
    cache.reader.order_register.assert_awaited_once()
    assert await cache.store.document(backdated) is None
    assert (await cache.history_order_with_pdf(backdated)).pdf


async def test_failed_register_retries_the_export_without_individual_history_scan(cache):
    old = datetime.now(UTC) - timedelta(days=5)
    historical = entries("В123ТТ00", 1)
    await cache.store.save_register((entries()[0], *historical), (PLATE,), started_at=old)
    cache.reader.order_register.side_effect = OneCReadError("Не подтверждена полнота общего реестра.")
    first = await cache.sync_fleet(DAY, pdf_limit=0)
    assert not first.index_complete and first.current_catalogue_complete and first.failures == 1
    assert await cache.history(PLATE) == entries()[:1]
    assert await cache.history_time(PLATE) == old and await cache.store.last_sync_day() is None
    assert await cache.store.register_time(require_complete=True) == old
    second = await cache.sync_fleet(DAY, pdf_limit=0)
    assert not second.index_complete and not second.failures
    cache.reader.order_register.assert_awaited_once()
    cache._register_retry_at = 0
    cache.reader.order_register.side_effect = None
    cache.reader.order_register.return_value = (*entries(), *entries(OTHER, 1), *historical)
    assert (await cache.sync_fleet(DAY, pdf_limit=0)).index_complete
    assert cache.reader.order_register.await_count == 2
    assert await cache.store.last_sync_day() == DAY
    cache.reader.history.assert_not_awaited()
    cache.reader.fleet_vehicles.assert_not_awaited()


async def test_login_loss_aborts_without_replacing_a_previously_saved_document(cache):
    await cache.sync_vehicle(PLATE, pdf_limit=1)
    old = await cache.store.document(entries()[0])
    cache.reader.order_register.side_effect = OneCUnavailableError("Войдите в 1С.")
    with pytest.raises(OneCUnavailableError, match="Войдите"):
        await cache.sync_fleet(DAY)
    assert await cache.store.last_sync_day() is None
    assert (await cache.history_order_with_pdf(entries()[0])).pdf == old.pdf


@pytest.mark.parametrize("has_previous_catalogue", [True, False])
async def test_empty_current_fleet_does_not_block_register_or_replace_legacy_catalogue(cache, has_previous_catalogue):
    from zakaz.repair_export import load_repair_export

    async def catalogue():
        async with cache.store.sessions() as session:
            row = await session.get(ServiceMeta, "fleet.catalogue_at")
            cards = await session.scalars(select(FleetVehicleRow.code).order_by(FleetVehicleRow.code))
            return (row.value if row else None), tuple(cards)

    old_register = None
    if has_previous_catalogue:
        old_register = datetime.now(UTC) - timedelta(days=3)
        await cache.store.replace_fleet((FleetVehicle("old", PLATE),))
        await cache.store.save_register(entries(), (PLATE,), started_at=old_register)
    old_catalogue = await catalogue()

    recovered = cache.reader.current_fleet_vehicles.return_value
    cache.reader.current_fleet_vehicles.side_effect = [(), recovered]
    cache.reader.order_register.return_value = (*entries(), *entries(OTHER, 1))
    failed = await cache.sync_fleet(DAY, pdf_limit=0)

    assert failed.failures == 1 and failed.index_complete and not failed.current_catalogue_complete
    assert await catalogue() == old_catalogue
    register = await cache.store.register_time(require_complete=True)
    assert register is not None and register != old_register
    assert await cache.store.last_sync_day() is None
    cache.reader.order_register.assert_awaited_once()
    cutoff = datetime.combine(DAY, time(22), tzinfo=ZoneInfo("Europe/Moscow"))
    assert await load_repair_export(cache.store, since=cutoff) is None

    retried = await cache.sync_fleet(DAY, pdf_limit=0)

    assert retried.index_complete and retried.failures == 0
    assert await catalogue() == old_catalogue
    paired = await cache.store.register_time(require_complete=True)
    assert register < await cache.store.current_fleet_time() <= paired
    assert (await load_repair_export(cache.store, since=cutoff)).checked_at == paired
    assert await cache.store.search_plates("123") == (PLATE, OTHER)
    assert await cache.store.last_sync_day() == DAY
    assert (await cache.sync_fleet(DAY, pdf_limit=0)).index_complete
    assert await cache.store.register_time(require_complete=True) == paired
    assert cache.reader.order_register.await_count == 2
    cache.reader.fleet_vehicles.assert_not_awaited()


async def test_expiry_preserves_only_timestamped_composition_during_source_outage(cache):
    order, *_ = entries()
    old = datetime.now(UTC) - timedelta(days=210)
    await cache.store.save_history(PLATE, (order,), started_at=old)
    await cache.store.save_document(order, document(order), started_at=old)
    await cache.store.prune_expired()
    cache.reader.history_order_with_pdf.side_effect = OneCUnavailableError("Сеанс закрыт.")
    result = await cache.history_order_with_pdf(order)
    assert result.pdf is None and result.checked_at == old and order.matches_snapshot(result.snapshot)
    cache.reader.history_order_with_pdf.side_effect = OneCReadError("Выбранный заказ изменился.")
    with pytest.raises(OneCReadError, match="изменился"):
        await cache.history_order_with_pdf(order)
    cache.reader.history_order_with_pdf.side_effect = OneCUnavailableError("Сеанс закрыт.")
    with pytest.raises(OneCUnavailableError):
        await cache.history_order_with_pdf(replace(order, reason="Другой заказ"))


async def test_failed_global_scan_leaves_saved_orders_and_pdf_unchanged(cache):
    rows = entries()
    old = datetime.now(UTC) - timedelta(days=3)
    await cache.store.save_register(rows, (PLATE,), started_at=old)
    await cache.store.save_document(rows[0], document(rows[0]), started_at=old)
    saved = await cache.store.document(rows[0])
    cache.reader.order_register.side_effect = OneCReadError("Неполный регистр.")
    assert not (await cache.sync_fleet(DAY, pdf_limit=0)).index_complete
    assert await cache.store.history_with_time(PLATE) == (rows, old)
    assert saved is not None and await cache.store.document(rows[0]) == saved
    assert await cache.store.register_time(require_complete=True) == old
    assert await cache.store.last_sync_day() is None
    cache.reader.history.assert_not_awaited()


async def test_cached_requests_during_long_register_scan_and_immediate_notice_on_live_miss(cache):
    rows = entries()
    await cache.store.save_history(PLATE, rows)
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_register():
        started.set()
        await finish.wait()
        return rows

    cache.reader.order_register.side_effect = slow_register
    job = asyncio.create_task(cache.sync_fleet(DAY, pdf_limit=0))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert await asyncio.wait_for(cache.history(PLATE), 1) == rows
        with pytest.raises(OneCUnavailableError, match="сверка"):
            await asyncio.wait_for(cache.history("С777АС00"), 1)
    finally:
        finish.set()
        await job


async def test_out_of_fleet_history_is_included_in_fragment_choices_with_coverage(cache):
    outside = "В123ТТ00"
    legacy = "С123ХХ00"
    await cache.store.replace_fleet((FleetVehicle("legacy", legacy),))
    await cache.store.save_history(outside, entries(outside, 1))
    assert await cache.store.search_plates_with_coverage("123") == ((outside,), False)
    cache.reader.current_fleet_vehicles.return_value = (FleetVehicle("active", PLATE, "A", "9999012345"),)
    await cache.ensure_current_fleet()
    assert await cache.store.search_plates_with_coverage("123") == ((PLATE, outside), False)
    cache.reader.search_plates.return_value = (OTHER,)
    assert await cache.search_plates("123") == (PLATE, outside, OTHER)
    await cache.store.save_register(entries(outside, 1), (PLATE,), started_at=datetime.now(UTC))
    assert await cache.store.search_plates_with_coverage("123") == ((PLATE, outside), True)
    assert await cache.search_plates("123") == (PLATE, outside)
    assert await cache.history(outside) == entries(outside, 1)
    cache.reader.history.assert_not_awaited()
    cache.reader.search_plates.assert_awaited_once()


@pytest.mark.parametrize("status", ["present", "absent", "error"])
@pytest.mark.parametrize("plate", [PLATE, "В123ТТ00"])
async def test_disappearing_row_requires_independent_confirmation_before_pdf_deletion(cache, status, plate):
    old = datetime.now(UTC) - timedelta(days=2)
    one, two, three = entries(plate, 3)
    await cache.store.save_register((one, two), (plate,), started_at=old)
    await cache.store.save_document(two, document(two), started_at=old)
    cache.reader.order_register.return_value = (one, three)
    if status == "error":
        cache.reader.history.side_effect = OneCReadError("Недостаточно данных.")
    else:
        cache.reader.history.side_effect = None
        cache.reader.history.return_value = (one, three) if status == "absent" else (one, two, three)
    stats = await cache.sync_fleet(DAY, pdf_limit=0)
    cache.reader.history.assert_awaited_once_with(plate, background=True, refresh=True)
    assert stats.index_complete is (status == "absent")
    rows, stamp = await cache.store.history_with_time(plate)
    assert one in rows and three in rows
    assert (two in rows) is (status != "absent")
    assert (await cache.store.document(two) is not None) is (status != "absent")
    if status == "error":
        assert stamp == old
    if status != "absent":
        assert await cache.store.register_time() == old
        assert await cache.store.register_time(require_complete=True) is None


async def test_contract_deferral_keeps_the_last_confirmed_register_and_pdf(cache):
    old = datetime.now(UTC) - timedelta(days=2)
    one, two, three = entries(count=3)
    await cache.store.save_register((one, two), (PLATE,), started_at=old)
    await cache.store.save_document(two, document(two), started_at=old)
    cache.reader.order_register.return_value = (one, three)
    cache.reader.history.side_effect = OneCBackgroundDeferred("test deferral")

    with pytest.raises(OneCBackgroundDeferred):
        await cache.sync_fleet(DAY, pdf_limit=0)

    cache.reader.history.assert_awaited_once_with(PLATE, background=True, refresh=True)
    assert await cache.store.history_with_time(PLATE) == ((one, two), old)
    assert await cache.store.register_time(require_complete=True) == old
    assert await cache.store.document(two) is not None


async def test_fileless_verified_change_retires_pdf_and_preserves_complete_rows_on_partial_read(cache):
    old = datetime.now(UTC) - timedelta(days=8)
    order = entries(count=1)[0]
    await cache.store.save_history(PLATE, (order,), started_at=old)
    original = document(order)
    complete = original.snapshot.model_copy(update={"source_identity_verified": True,
                                                    "source_row_counts_verified": True})
    await cache.store.save_document(order, replace(original, snapshot=complete), started_at=old)
    # A successful reread with no printout cannot extend the previous file's validity.
    cache.reader.prefetch_history_order.side_effect = None
    cache.reader.prefetch_history_order.return_value = HistoryOrderDocument(complete, None)
    await cache._read_document(order)
    assert (await cache.store.document(order)).checked_at == old
    revised = complete.model_copy(update={"materials": [SnapshotLine(name="Другой фильтр")]})
    partial = revised.model_copy(update={"issues": ["materials.row_count_unverified"]})
    cache.reader.prefetch_history_order.return_value = HistoryOrderDocument(partial, None)
    await cache._read_document(order)
    assert (await cache.store.document(order)).snapshot == complete
    cache.reader.prefetch_history_order.return_value = HistoryOrderDocument(
        revised.model_copy(update={"issues": ["works.row_count_unverified"]}), None)
    await cache._read_document(order)
    assert await cache.store.document(order) is None
    assert await cache.store.snapshot(order) == (complete, old)
    assert not await cache.store.save_document(order, replace(original, snapshot=complete), started_at=old)
    await cache.store.save_document(order, replace(original, snapshot=complete), started_at=datetime.now(UTC))
    cache.reader.prefetch_history_order.return_value = HistoryOrderDocument(revised, None)
    await cache._read_document(order)
    assert await cache.store.document(order) is None
    saved, checked = await cache.store.snapshot(order)
    assert saved == revised and checked > old
    cache.reader.history_order_with_pdf.side_effect = OneCUnavailableError("Сеанс завершён.")
    offline = await cache.history_order_with_pdf(order)
    assert offline.pdf is None and offline.snapshot == revised and offline.checked_at == checked


async def test_night_budget_is_shared_across_retries_and_missing_files_precede_revision(cache):
    rows = entries(count=10)
    old = datetime.now(UTC) - timedelta(days=9)
    await cache.store.save_history(PLATE, rows, started_at=old)
    await cache.store.save_document(rows[-1], document(rows[-1]), started_at=old)
    cache.reader.order_register.return_value = rows
    first = await cache.sync_fleet(DAY, pdf_limit=5)
    calls = [c.args[0] for c in cache.reader.history_order_with_pdf.await_args_list]
    assert first.pdfs == len(calls) == 5
    assert calls == list(rows[:5])
    assert (await cache.sync_fleet(DAY, pdf_limit=5)).pdfs == 0


@pytest.mark.parametrize(("clock", "first", "last"), [
    ("2026-11-18T21:00:00+00:00", date(2026, 8, 19), date(2026, 11, 19)),
    ("2024-05-30T21:00:00+00:00", date(2024, 2, 29), date(2024, 5, 31)),
    ("2025-01-30T21:00:00+00:00", date(2024, 10, 31), date(2025, 1, 31)),
])
def test_prefetch_window_includes_both_moscow_calendar_dates(cache, clock, first, last):
    now = datetime.fromisoformat(clock)
    assert pdf_date_window(now) == (first, last)
    rows = [OrderCandidate(str(i), day.strftime("%d.%m.%Y") + suffix, PLATE) for i, (day, suffix) in enumerate([
        (first - timedelta(days=1), " 23:59:59"), (first, ""), (last, " 9:05:12"), (last + timedelta(days=1), ""),
    ])]
    assert cache._pdf_queue([(row, None) for row in rows], now) == [(rows[2], None), (rows[1], None)]


async def test_backfill_resumes_skips_damaged_order_and_leaves_register_schedule_alone(cache, monkeypatch):
    current = entries(count=4)
    await cache.store.save_history(PLATE, (*current, OrderCandidate("OLD", "01.01.2020", PLATE)))
    await cache.store.save_document(current[0], document(current[0]))
    clock = 1000
    monkeypatch.setattr("zakaz.fleet_sync.monotonic", lambda: clock)

    def fail_one(order):
        if order == current[1]:
            raise OneCReadError("Печатная форма не готова.")
        return document(order)

    cache.reader.prefetch_history_order.side_effect = fail_one
    first = await cache.backfill_recent_pdfs(limit=2)
    assert (first.orders, first.pdfs, first.failures) == (3, 1, 1)
    second = await cache.backfill_recent_pdfs(limit=2)
    assert (second.orders, second.pdfs, second.failures) == (2, 1, 0)
    deferred = await cache.backfill_recent_pdfs()
    assert (deferred.orders, deferred.pdfs, deferred.failures) == (1, 0, 0)
    clock += 3601
    cache.reader.prefetch_history_order.side_effect = document
    assert (await cache.backfill_recent_pdfs()).pdfs == 1
    assert (await cache.backfill_recent_pdfs()).orders == 0
    assert [c.args[0] for c in cache.reader.prefetch_history_order.await_args_list] == [
        current[1], current[2], current[3], current[1],
    ]
    assert await cache.store.last_sync_day() is None
    cache.reader.order_register.assert_not_awaited()


async def test_disputed_plate_uses_only_its_latest_order_even_if_earlier_vin_is_missing(cache):
    await cache.store.replace_fleet((FleetVehicle("retired1", OTHER), FleetVehicle("retired2", OTHER)))
    last = OrderCandidate("A", "2.10.2020 9:01:15", PLATE)
    older = OrderCandidate("Z", "12.9.2020 23:00:00", PLATE)
    await cache.store.save_history(OTHER, (OrderCandidate("single", "1.2.2020", OTHER),))
    await cache.store.save_history(PLATE, (older, last))
    before = date(2021, 1, 1)
    assert await latest_old_orders_without_vin(cache.store.sessions, before) == []
    await cache.store.replace_current_fleet(
        (*cache.reader.current_fleet_vehicles.return_value,
         FleetVehicle("duplicate", PLATE, "Авто", "1100000003")), started_at=datetime.now(UTC),
    )
    assert await latest_old_orders_without_vin(cache.store.sessions, before) == [last]

    async with cache.store.sessions.begin() as session:
        await session.execute(update(FleetOrderRow).where(FleetOrderRow.plate == PLATE,
            FleetOrderRow.number == last.number).values(vin_conflict=True))
    assert await latest_old_orders_without_vin(cache.store.sessions, before) == []
    assert await latest_old_orders_without_vin(cache.store.sessions, before, plate=PLATE) == []
    async with cache.store.sessions.begin() as session:
        await session.execute(update(FleetOrderRow).where(FleetOrderRow.plate == PLATE,
            FleetOrderRow.number == last.number).values(vin_conflict=False))

    await cache.store.save_history(PLATE, (older, replace(last, vin="XTA12345678901234")))
    assert await latest_old_orders_without_vin(cache.store.sessions, before) == []
    await cache.store.save_history(PLATE, (older, last, OrderCandidate("now", "02.01.2021", PLATE)))
    assert await latest_old_orders_without_vin(cache.store.sessions, before) == []


@pytest.fixture
async def duplicate_cache(cache):
    await cache.store.replace_current_fleet((
        FleetVehicle("one", PLATE, "Авто", "1100000001"),
        FleetVehicle("two", PLATE, "Авто", "1100000002"),
    ), started_at=datetime.now(UTC))
    return cache


async def test_old_vin_queue_skips_ambiguous_day_instead_of_selecting_by_number(duplicate_cache):
    cache = duplicate_cache
    at_noon = OrderCandidate("A", "12.02.2020 12:00:00", PLATE)
    date_only = OrderCandidate("Z", "12.02.2020", PLATE)
    await cache.store.save_history(PLATE, (at_noon, date_only))
    assert await latest_old_orders_without_vin(cache.store.sessions, date(2021, 1, 1)) == []


async def test_older_vin_work_shares_five_slots_and_a_verified_blank_survives_pdf_expiry(duplicate_cache):
    cache = duplicate_cache
    latest = OrderCandidate("OLD-LAST", "02.02.2020", PLATE)
    await cache.store.save_history(PLATE, (OrderCandidate("OLDER", "01.02.2020", PLATE), latest))
    await cache.store.save_history(OTHER, entries(OTHER, 6))
    first = await cache.backfill_recent_pdfs(limit=25)
    calls = [c.args[0] for c in cache.reader.prefetch_history_order.await_args_list]
    assert first.pdfs == len(calls) == 5
    assert [o for o in calls if o.plate == PLATE] == [latest]
    assert len([o for o in calls if o.plate == OTHER]) == 4

    # Expiring the bytes does not undo a successful check of the same document with no VIN.
    await cache.store.prune_expired(now=datetime.now(UTC) + timedelta(days=210))
    assert await latest_old_orders_without_vin(cache.store.sessions, date(2021, 1, 1)) == []
    changed = replace(latest, mileage=15000)
    await cache.store.save_history(PLATE, (changed,))
    assert await latest_old_orders_without_vin(cache.store.sessions, date(2021, 1, 1)) == [changed]


async def test_old_vin_read_waits_for_night_retries_after_failure_and_rechecks_new_evidence(duplicate_cache, monkeypatch):
    cache = duplicate_cache
    order = OrderCandidate("OLD", "01.01.2020", PLATE)
    await cache.store.save_history(PLATE, (order,))
    monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window", lambda now=None: 300)
    await cache.backfill_recent_pdfs()
    cache.reader.prefetch_history_order.assert_not_awaited()
    monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window", lambda now=None: 0)
    clock = 200
    monkeypatch.setattr("zakaz.fleet_sync.monotonic", lambda: clock)
    cache.reader.prefetch_history_order.side_effect = OneCReadError("Повторите запрос")
    assert (await cache.backfill_recent_pdfs()).failures == 1
    assert (await cache.backfill_recent_pdfs()).failures == 0
    assert cache.reader.prefetch_history_order.await_count == 1
    clock += 3601
    cache.reader.prefetch_history_order.side_effect = document
    original = cache._prefetch

    async def index_updated(candidate, stats, **kwargs):
        await cache.store.save_history(PLATE, (replace(order, vin="XTA12345678901234"),))
        await original(candidate, stats, **kwargs)

    monkeypatch.setattr(cache, "_prefetch", index_updated)
    assert (await cache.backfill_recent_pdfs()).pdfs == 0
    assert cache.reader.prefetch_history_order.await_count == 1


async def test_old_vin_pdf_failure_with_saved_snapshot_is_retried(duplicate_cache, monkeypatch):
    cache = duplicate_cache
    order = OrderCandidate("OLD", "01.01.2020", PLATE)
    await cache.store.save_history(PLATE, (order,))
    snapshot = document(order).snapshot.model_copy(update={
        "source_identity_verified": True, "source_row_counts_verified": True,
    })
    cache.reader.prefetch_history_order.side_effect = [HistoryOrderDocument(snapshot, None), document(order)]
    clock = 10
    monkeypatch.setattr("zakaz.fleet_sync.monotonic", lambda: clock)
    assert (await cache.backfill_recent_pdfs()).failures == 1
    assert await cache.store.snapshot(order) is not None
    assert not (await cache.backfill_recent_pdfs()).pdfs
    clock += 3601
    assert (await cache.backfill_recent_pdfs()).pdfs == 1
    assert not (await cache.backfill_recent_pdfs()).orders
    assert cache.reader.prefetch_history_order.await_count == 2


async def test_concurrent_backfill_rechecks_file_under_shared_lock(cache):
    order = entries(count=1)[0]
    await cache.store.save_history(PLATE, (order,))
    entered, finish = asyncio.Event(), asyncio.Event()

    async def slow_read(_):
        entered.set()
        await finish.wait()
        return document(order)

    cache.reader.prefetch_history_order.side_effect = slow_read
    first = asyncio.create_task(cache.backfill_recent_pdfs(limit=1))
    await entered.wait()
    second = asyncio.create_task(cache.backfill_recent_pdfs(limit=1))
    finish.set()
    a, b = await asyncio.gather(first, second)
    assert (a.pdfs, b.pdfs) == (1, 0)
    cache.reader.prefetch_history_order.assert_awaited_once_with(order)


async def test_interactive_pdf_waits_for_current_printout_then_takes_precedence(cache, monkeypatch):
    current = entries(count=2)
    old = OrderCandidate("OLD", "01.01.2020", PLATE)
    await cache.store.save_history(PLATE, (*current, old))
    entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Queue()
    trace = []
    original_timeout = asyncio.timeout

    def observe_wait(delay):
        queued.put_nowait(delay)
        return original_timeout(delay)

    async def background(order):
        trace.append(("background", order))
        entered.set()
        await release.wait()
        return document(order)

    async def interactive(order):
        trace.append(("interactive", order))
        return document(order)

    cache.reader.prefetch_history_order = AsyncMock(side_effect=background)
    cache.reader.history_order_with_pdf = AsyncMock(side_effect=interactive)
    batch = asyncio.create_task(cache.backfill_recent_pdfs(limit=2))
    await entered.wait()
    monkeypatch.setattr(asyncio, "timeout", observe_wait)
    old_request = asyncio.create_task(cache.history_order_with_pdf(old))
    assert await asyncio.wait_for(queued.get(), 2) == 120
    next_request = asyncio.create_task(cache.history_order_with_pdf(current[1]))
    assert await asyncio.wait_for(queued.get(), 2) == 120
    with pytest.raises(OneCUnavailableError, match="Сеанс 1С занят"):
        await cache.preview_fill(None)
    release.set()
    first, second, stats = await asyncio.gather(old_request, next_request, batch)
    assert first.pdf and second.pdf and stats.pdfs == 1
    assert trace == [("background", current[0]), ("interactive", old), ("interactive", current[1])]


async def test_cancelled_background_pdf_resets_the_normal_wait(cache, monkeypatch):
    order = entries(count=1)[0]
    await cache.store.save_history(PLATE, (order,))
    entered = asyncio.Event()

    async def block(_):
        entered.set()
        await asyncio.Future()

    cache.reader.prefetch_history_order.side_effect = block
    batch = asyncio.create_task(cache.backfill_recent_pdfs())
    await entered.wait()
    batch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await batch
    delays = []
    original_timeout = asyncio.timeout

    def observe_wait(delay):
        delays.append(delay)
        return original_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", observe_wait)
    async with cache._interactive_browser():
        assert delays == [10]


async def test_backfill_stops_on_unavailable_source_and_space_before_writing(cache):
    order = entries(count=1)[0]
    await cache.store.save_history(PLATE, (order,))
    cache.store.require_pdf_space.side_effect = OneCUnavailableError("Мало места")
    with pytest.raises(OneCUnavailableError, match="Мало места"):
        await cache.backfill_recent_pdfs()
    cache.reader.prefetch_history_order.assert_not_awaited()
    cache.store.require_pdf_space.side_effect = (None, OneCUnavailableError("Мало места"))
    with pytest.raises(OneCUnavailableError, match="Мало места"):
        await cache.backfill_recent_pdfs()
    assert await cache.store.document(order) is None
    cache.store.require_pdf_space.side_effect = None
    cache.reader.prefetch_history_order.side_effect = OneCUnavailableError("Войдите в 1С")
    with pytest.raises(OneCUnavailableError, match="Войдите"):
        await cache.backfill_recent_pdfs()


async def test_cached_requests_bypass_night_job_and_interactive_miss_is_next(cache):
    await cache.store.save_history(PLATE, entries()[:1])
    occupied, resume = asyncio.Event(), asyncio.Event()
    trace = []

    async def history(plate):
        trace.append(plate)
        if plate == OTHER:
            occupied.set()
            await resume.wait()
        return entries(plate)

    cache.reader.history.side_effect = history
    job = asyncio.create_task(cache.sync_vehicle(OTHER, pdf_limit=1))
    await occupied.wait()
    assert await cache.history(PLATE) == entries()[:1]
    interactive = asyncio.create_task(cache.history("А777ВВ00"))
    await asyncio.sleep(0)
    resume.set()
    await asyncio.gather(job, interactive)
    assert trace == [OTHER, "А777ВВ00"]


@pytest.mark.parametrize(("at", "first_day", "runs_now"), [
    ("2026-11-19T00:00:00+00:00", 19, False),  # 03:00 Moscow
    ("2026-11-19T18:59:59+00:00", 19, False),
    ("2026-11-19T19:00:00+00:00", 19, True),
    ("2026-11-19T19:01:00+00:00", 20, False),
])
async def test_first_evening_is_persisted_before_2200(cache, at, first_day, runs_now):
    now = datetime.fromisoformat(at)
    target = now.astimezone(ZoneInfo("Europe/Moscow")).date().replace(day=first_day)
    cache.sync_fleet = AsyncMock(return_value=SyncStats())

    async def stop(_):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cache, clock=lambda: now, sleep=stop)
    assert await cache.store.scheduled_from(target + timedelta(days=5)) == target
    assert bool(cache.sync_fleet.await_count) == runs_now


@pytest.mark.parametrize("at", ["03:00:00", "14:36:51", "21:59:59"])
@pytest.mark.parametrize("last", [None, "2026-12-08", "2026-12-14"])
async def test_daytime_restart_never_reads_fleet_even_with_missing_snapshot(cache, at, last):
    now = datetime.fromisoformat(f"2026-12-15T{at}+03:00")
    if last:
        await cache.store.scheduled_from(date(2026, 11, 18))
        await cache.store.set_sync_day(date.fromisoformat(last))
    cache.sync_fleet = AsyncMock(return_value=SyncStats())
    cache.ensure_auxiliary_fleets = AsyncMock()

    async def stop(delay):
        assert delay == (1 if at == "21:59:59" else 900)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cache, clock=lambda: now, sleep=stop)
    cache.sync_fleet.assert_not_awaited()
    cache.ensure_auxiliary_fleets.assert_not_awaited()
    cache.reader.current_fleet_vehicles.assert_not_awaited()
    assert await cache.store.last_sync_day() == (date.fromisoformat(last) if last else None)


async def test_overnight_retry_waits_for_next_evening_after_three(cache):
    await cache.store.scheduled_from(date(2026, 12, 8))
    await cache.store.set_sync_day(date(2026, 12, 8))
    moments = iter(datetime.fromisoformat(f"2026-12-15T{at}+03:00")
                   for at in ("00:01:00", "02:59:59", "03:00:00", "21:59:59", "22:00:00"))
    cache.sync_fleet = AsyncMock(return_value=SyncStats())
    cache.ensure_auxiliary_fleets = AsyncMock()
    attempts = []

    async def stop(delay):
        attempts.append((cache.sync_fleet.await_count, cache.ensure_auxiliary_fleets.await_count))
        if len(attempts) == 5:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cache, clock=lambda: next(moments), sleep=stop)
    assert attempts == [(1, 1), (2, 2), (2, 2), (2, 2), (3, 3)]
    assert [call.args[0] for call in cache.sync_fleet.await_args_list] == [date(2026, 12, 9)] * 3


async def test_window_closing_during_browser_wait_preserves_snapshot(cache, monkeypatch):
    entered = asyncio.Event()
    async def idle():
        entered.set()
        return False

    reader = CachedHistoryReader(cache.store, cache.reader, fill_queue_busy=idle)
    async with reader._browser:
        pending = asyncio.create_task(reader.ensure_current_fleet())
        await asyncio.wait_for(entered.wait(), 2)
        monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window", lambda now=None: 60)
    with pytest.raises(OneCBackgroundDeferred):
        await pending
    cache.reader.current_fleet_vehicles.assert_not_awaited()
    assert not reader._browser.locked()
    assert await cache.store.current_fleet_time() is None


@pytest.mark.parametrize("operation", ["order_register", "current_fleet_vehicles", "history"])
async def test_0300_cancels_long_read_without_partial_snapshot(cache, monkeypatch, operation):
    import zakaz.fleet_sync as sync

    cancelled = asyncio.Event()
    async def blocked(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    if operation == "history":
        previous = entries()
        await cache.store.save_register(previous, (PLATE,), started_at=datetime.now(UTC) - timedelta(days=2))
        cache.reader.order_register.return_value = previous[1:]
    getattr(cache.reader, operation).side_effect = blocked
    monkeypatch.setattr(sync, "_night_budget", lambda: 0.02)
    with pytest.raises(OneCBackgroundDeferred):
        await asyncio.wait_for(cache.sync_fleet(DAY, pdf_limit=0), 3)
    assert cancelled.is_set()
    assert not cache._browser.locked() and not cache._bulk_scanning
    assert await cache.store.last_sync_day() is None
    if operation == "history":
        assert await cache.store.history(PLATE) == previous
    else:
        assert await cache.store.register_time(require_complete=True) is None
    if operation == "current_fleet_vehicles":
        assert await cache.store.current_fleet_time() is None
    if operation != "history":
        cache.reader.history.assert_not_awaited()
    await cache.read_current(PLATE)
    cache.reader.read_current.assert_awaited_once_with(PLATE)


async def test_failed_export_resumes_after_restart_only_in_the_next_night_window(cache, monkeypatch):
    now = datetime.fromisoformat("2026-12-15T02:59:58+03:00")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("zakaz.fleet_sync.datetime", Clock)
    monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window", seconds_until_background_window)
    monkeypatch.setattr("zakaz.fleet_sync._night_budget", _night_budget)

    async def rejected_export():
        nonlocal now
        now = now.replace(hour=3, minute=0, second=0)
        raise OneCReadError("Неполный реестр.")

    cache.reader.order_register.side_effect = rejected_export
    assert not (await cache.sync_fleet(date(2026, 12, 14), pdf_limit=0)).index_complete
    assert await cache.store.last_sync_day() is None
    assert not cache._browser.locked()
    restarted = CachedHistoryReader(cache.store, cache.reader)
    with pytest.raises(OneCBackgroundDeferred):
        await restarted.sync_fleet(date(2026, 12, 14), pdf_limit=0)
    cache.reader.order_register.assert_awaited_once()

    now = now.replace(hour=22)
    cache.reader.order_register.side_effect = None
    assert (await restarted.sync_fleet(date(2026, 12, 14), pdf_limit=0)).index_complete
    assert cache.reader.order_register.await_count == 2
    assert await cache.store.last_sync_day() == now.date()
    cache.reader.history.assert_not_awaited()
    cache.reader.fleet_vehicles.assert_not_awaited()


async def test_existing_morning_schedule_moves_to_tonight_and_runs_only_once(cache):
    evening = datetime.fromisoformat("2026-11-18T22:00:00+03:00")
    tomorrow = evening.date() + timedelta(days=1)
    await cache.store.scheduled_from(tomorrow)
    times = iter((evening - timedelta(minutes=5), evening, evening + timedelta(minutes=1)))
    delays = []

    async def scan(day, **kwargs):
        await cache.store.save_register(entries(), (PLATE,), started_at=datetime.now(UTC))
        await cache.store.set_sync_day(day)
        return SyncStats(index_complete=True)

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 3:
            raise asyncio.CancelledError

    cache.sync_fleet = AsyncMock(side_effect=scan)
    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cache, clock=lambda: next(times), sleep=sleep)
    cache.sync_fleet.assert_awaited_once_with(evening.date(), catalogue_confirmed=True, defer_pdfs=True)
    assert delays == [300, 1, 900]
    assert await cache.store.scheduled_from(tomorrow) == evening.date()


async def test_persisted_schedule_catches_up_and_retries_after_login(cache):
    target = await cache.store.scheduled_from(DAY - timedelta(days=2))
    stamp = datetime.combine(DAY, time(22, 30), tzinfo=ZoneInfo("Europe/Moscow"))
    attempts = []

    async def scan(day, **kwargs):
        attempts.append(day)
        if len(attempts) == 1:
            raise OneCReadError("Войдите в 1С.")
        await cache.store.set_sync_day(DAY)
        return SyncStats(index_complete=True)

    async def sleep(delay):
        if len(attempts) == 2:
            raise asyncio.CancelledError
        assert delay == 900

    cache.sync_fleet = scan
    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cache, clock=lambda: stamp, sleep=sleep)
    assert attempts == [target, target] and await cache.store.last_sync_day() == DAY


async def test_overdue_schedule_resumes_after_restarted_fill_queue_drains(cache, service):  # noqa: F811
    target = DAY - timedelta(days=1)
    await cache.store.scheduled_from(target)
    await cache.store.set_sync_day(target - timedelta(days=1))
    now = datetime.combine(DAY, time(22, 30), tzinfo=ZoneInfo("Europe/Moscow"))
    _, _, draft = await stored_draft(service)
    queue = FillJobStore(service.sessions)
    await queue.enqueue(200, draft.id, draft.version)
    claim = await queue.claim("before-restart")
    reader = CachedHistoryReader(cache.store, cache.reader, fill_queue_busy=queue.blocks_fleet_sync)

    async def stop(delay):
        assert delay == 30
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(reader, clock=lambda: now, sleep=stop)
    assert not reader._browser.locked()
    await queue.release("before-restart")
    queue = FillJobStore(service.sessions)
    restarted = CachedHistoryReader(cache.store, cache.reader, fill_queue_busy=queue.blocks_fleet_sync)
    waits = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) == 1:
            assert await cache.store.last_sync_day() == target - timedelta(days=1)
            cache.reader.current_fleet_vehicles.assert_not_awaited()
            cache.reader.fleet_vehicles.assert_not_awaited()
            cache.reader.order_register.assert_not_awaited()
            job = await queue.claim("after-restart")
            assert job.row_id == claim.row_id
            assert await queue.begin(job, "after-restart")
            assert await queue.finish(job, "after-restart", "done", "Заполнено")
        else:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(restarted, clock=lambda: now, sleep=sleep)

    assert waits == [30, 1]
    assert [call.kwargs.get("base", "Alpha") for call in cache.reader.current_fleet_vehicles.await_args_list] == [
        "Alpha", "Beta", "Gamma",
    ]
    cache.reader.fleet_vehicles.assert_not_awaited()
    cache.reader.order_register.assert_awaited_once()
    assert await cache.store.last_sync_day() == DAY


async def test_fleet_rechecks_queue_after_waiting_for_browser_and_leaves_manual_reads_available(cache):
    checked = asyncio.Event()
    queue_busy = False

    async def fill_queue_busy():
        checked.set()
        return queue_busy

    cached = CachedHistoryReader(cache.store, cache.reader, fill_queue_busy=fill_queue_busy)
    async with cached._browser:
        scheduled = asyncio.create_task(cached.ensure_current_fleet())
        await checked.wait()
        assert not scheduled.done()
        queue_busy = True

    with pytest.raises(OneCBackgroundDeferred):
        await scheduled
    cache.reader.current_fleet_vehicles.assert_not_awaited()
    assert await cached.store.current_fleet_time() is None
    assert not cached._browser.locked()
    with pytest.raises(OneCBackgroundDeferred):
        await cached.check_vehicle_directory()
    await cached.read_current(PLATE)
    cache.reader.read_current.assert_awaited_once_with(PLATE)
    rows = await cached.history(PLATE)
    assert (await cached.history_order_with_pdf(rows[0])).pdf


@pytest.mark.parametrize("first_base", ["Alpha", "Beta"])
async def test_new_fill_job_stops_next_catalogue_read_after_current_read_finishes(cache, first_base):
    queue_busy = False
    vehicle = cache.reader.current_fleet_vehicles.return_value[0]

    async def read_current_fleet(*, base="Alpha"):
        nonlocal queue_busy
        assert base == first_base
        queue_busy = True
        return (vehicle,)

    cache.reader.current_fleet_vehicles.side_effect = read_current_fleet
    cached = CachedHistoryReader(cache.store, cache.reader, fill_queue_busy=AsyncMock(side_effect=lambda: queue_busy))
    await cache.store.scheduled_from(DAY)
    now = datetime.combine(DAY, time(22, 30), tzinfo=ZoneInfo("Europe/Moscow"))
    if first_base == "Beta":
        await cache.store.set_sync_day(DAY)
        await cache.store.replace_current_fleet((vehicle,), started_at=datetime.now(UTC))
        await cache.store.save_register(entries(), (PLATE,), started_at=datetime.now(UTC))

    async def stop(delay):
        assert delay == 30
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cached, clock=lambda: now, sleep=stop)
    calls = cache.reader.current_fleet_vehicles.await_args_list
    assert [call.kwargs.get("base", "Alpha") for call in calls] == [first_base]
    assert await cached.store.current_fleet_time(base=first_base) is not None
    assert (await cached.store.last_sync_day()) == (DAY if first_base == "Beta" else None)
    cache.reader.fleet_vehicles.assert_not_awaited()
    cache.reader.order_register.assert_not_awaited()


async def test_paused_overdue_fleet_sync_keeps_checkpoint_and_resumes_at_deadline(cache, caplog):
    due = DAY - timedelta(days=1)
    await cache.store.scheduled_from(due)
    previous = due - timedelta(days=1)
    await cache.store.set_sync_day(previous)
    resume = datetime.combine(DAY, time(19), tzinfo=ZoneInfo("Europe/Moscow"))
    times = iter([resume - timedelta(minutes=20), resume - timedelta(minutes=5), resume,
                  resume.replace(hour=22)])
    caplog.set_level("INFO", logger="zakaz.fleet_sync")
    cache.sync_fleet = AsyncMock(return_value=SyncStats())
    delays = []

    async def sleep(delay):
        delays.append(delay)
        assert await cache.store.last_sync_day() == previous
        if len(delays) == 4:
            raise asyncio.CancelledError
        cache.sync_fleet.assert_not_awaited()

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cache, resume_at=resume, clock=lambda: next(times), sleep=sleep)
    cache.sync_fleet.assert_awaited_once_with(due, catalogue_confirmed=True, defer_pdfs=True)
    assert delays == [900, 300, 900, 900]
    assert caplog.messages.count(f"1C fleet sync paused until {resume.isoformat()}") == 1


async def test_current_directory_snapshot_preserves_history_and_defends_new_forms(cache):
    from zakaz.one_c_fill import FillHeader, FillPlan
    plate = "Р507АТ000"
    old = (
        FleetVehicle("901", plate, "Volkswagen Polo", "9000000101"),
        FleetVehicle("9 003", plate, "Volkswagen Polo", "9000000102"),
        FleetVehicle("9 002", plate, "Volkswagen Polo", "9000000103"),
    )
    await cache.store.replace_fleet(old)
    read = cache.reader
    read.preview_fill = AsyncMock()
    read.save_test_order = AsyncMock()
    plan = FillPlan(FillHeader(DAY, plate, None, "Volkswagen Polo", 180_000, "repair", False), (), (), ())
    with pytest.raises(OneCReadError, match="ещё не подтверждён"):
        await cache.preview_fill(plan)
    read.preview_fill.assert_not_awaited()

    started = datetime.now(UTC)
    await cache.store.replace_current_fleet((old[1],), started_at=started)
    for partial in ((), (old[0], FleetVehicle("9006", plate))):
        with pytest.raises(ValueError):
            await cache.store.replace_current_fleet(partial, started_at=started + timedelta(seconds=1))
    await cache.store.replace_current_fleet((old[0],), started_at=started - timedelta(seconds=1))
    assert await cache.store.current_vehicle_certificates(plate) == ("9000000102",)

    await cache.preview_fill(plan)
    assert read.preview_fill.call_args.args[0].header.recovered_plate_certificate == "9000000102"
    assert plan.header.recovered_plate_certificate is None
    with pytest.raises(OneCReadError, match="СТС в плане отличается"):
        await cache.save_test_order(replace(plan, header=replace(plan.header, recovered_plate_certificate="9000000503")),
                                    AsyncMock())
    read.save_test_order.assert_not_awaited()

    await cache.store.replace_current_fleet(old[:2], started_at=started + timedelta(seconds=2))
    with pytest.raises(OneCReadError, match="единственная актуальная"):
        await cache.save_test_order(plan, AsyncMock())
    read.save_test_order.assert_not_awaited()
    async with cache.store.sessions() as session:
        assert set(await session.scalars(select(FleetVehicleRow.code).where(FleetVehicleRow.plate == plate))) == {
            "901", "9 003", "9 002",
        }


async def test_bootstrap_current_catalogue_on_completed_day_waits_for_explicit_pause(cache):
    today = DAY + timedelta(days=1)
    resume = datetime.combine(today, time(1), tzinfo=ZoneInfo("Europe/Moscow"))
    yesterday = today - timedelta(days=1)
    await cache.store.scheduled_from(yesterday)
    await cache.store.set_sync_day(yesterday)
    alpha_reads = iter([
        OneCReadError("Не подтверждён отбор"),
        (FleetVehicle("9006", PLATE, "Volkswagen Polo", "9000000504"),),
    ])

    async def read_current(*, base="Alpha"):
        if base != "Alpha":
            raise OneCReadError("Справочник не открыт")
        result = next(alpha_reads)
        if isinstance(result, OneCReadError):
            raise result
        return result

    cache.reader.current_fleet_vehicles.side_effect = read_current
    moments = iter([resume - timedelta(minutes=5), resume, resume + timedelta(minutes=15)])
    states = []

    async def stop(delay):
        alpha_calls = sum(not call.kwargs for call in cache.reader.current_fleet_vehicles.await_args_list)
        states.append((delay, alpha_calls,
                       await cache.store.current_vehicle_certificates(PLATE)))
        if len(states) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_scheduled_sync(cache, resume_at=resume, clock=lambda: next(moments), sleep=stop)

    assert states == [(300, 0, None), (900, 1, None), (900, 2, ("9000000504",))]
    cache.reader.fleet_vehicles.assert_not_awaited()
    # Restoring the missing directory also requires a fresh register before enabling PDF reads.
    cache.reader.order_register.assert_awaited_once()
    assert await cache.store.register_time(require_complete=True) >= await cache.store.current_fleet_time()
    cache.reader.history.assert_not_awaited()
    assert await cache.store.last_sync_day() == yesterday


async def test_alpha_only_orders_still_refresh_both_auxiliary_catalogues_at_night(cache):
    assert not cache.multi_base
    cache.reader.current_fleet_vehicles.return_value = (FleetVehicle("1", PLATE, "Model", "9999012345"),)
    await cache.ensure_auxiliary_fleets(cutoff=datetime(2026, 12, 9, tzinfo=UTC))
    assert [call.kwargs["base"] for call in cache.reader.current_fleet_vehicles.await_args_list] == ["Beta", "Gamma"]


async def test_invalid_beta_timestamp_does_not_prevent_gamma_refresh(cache, monkeypatch):
    cutoff = datetime.now(UTC) - timedelta(minutes=1)
    original = cache.store.current_fleet_time

    async def current_time(*, base):
        if base == "Beta":
            raise ValueError("Invalid timestamp")
        return await original(base=base)

    monkeypatch.setattr(cache.store, "current_fleet_time", current_time)
    await cache.ensure_auxiliary_fleets(cutoff=cutoff)
    cache.reader.current_fleet_vehicles.assert_awaited_once_with(base="Gamma")
    assert await original(base="Gamma") >= cutoff
    assert await original(base="Beta") is None


async def test_fill_job_arriving_during_excel_baseline_check_preempts_read(cache, monkeypatch):
    cache.reader.fleet_excel_enabled = True
    cache._fill_queue_busy = AsyncMock(return_value=False)
    original = cache.store.current_fleet_snapshot

    async def snapshot(*, base):
        result = await original(base=base)
        cache._fill_queue_busy.return_value = True
        return result

    monkeypatch.setattr(cache.store, "current_fleet_snapshot", snapshot)
    with pytest.raises(OneCBackgroundDeferred):
        await cache.ensure_auxiliary_fleets(cutoff=datetime.now(UTC))
    cache.reader.current_fleet_vehicles.assert_not_awaited()
    assert not cache._browser.locked() and not cache._bulk_scanning


async def test_auxiliary_catalogues_keep_independent_last_complete_snapshots(cache):
    cutoff = datetime(2026, 12, 9, tzinfo=UTC)
    alpha = FleetVehicle("1", PLATE, "Alpha model", "9000000504")
    beta = FleetVehicle("1", OTHER, "Beta model", "9999012345")
    old_beta = FleetVehicle("1", OTHER, "Old Beta model", "9999012345")
    gamma = FleetVehicle("1", PLATE, "Gamma model", "9999012345")
    await cache.store.replace_current_fleet((alpha,), started_at=cutoff)
    await cache.store.replace_current_fleet((old_beta,), base="Beta", started_at=cutoff - timedelta(days=1))
    cache.reader.current_fleet_vehicles.side_effect = [(), (gamma,), (beta,)]

    await cache.ensure_auxiliary_fleets(cutoff=cutoff)
    assert (await cache.store.current_fleet_snapshot(base="Beta"))["vehicles"][0]["model"] == old_beta.model
    assert (await cache.store.current_fleet_snapshot(base="Gamma"))["vehicles"][0]["model"] == gamma.model
    await cache.ensure_auxiliary_fleets(cutoff=cutoff)
    await cache.store.replace_current_fleet((alpha,), base="Beta", started_at=cutoff)

    assert [call.kwargs["base"] for call in cache.reader.current_fleet_vehicles.await_args_list] == [
        "Beta", "Gamma", "Beta",
    ]
    for base, vehicle in (("Alpha", alpha), ("Beta", beta), ("Gamma", gamma)):
        snapshot = await cache.store.current_fleet_snapshot(base=base)
        assert snapshot["base"] == base
        assert snapshot["vehicles"][0]["code"] == vehicle.code
        assert snapshot["vehicles"][0]["model"] == vehicle.model
    assert await cache.store.current_vehicle_certificates(PLATE) == ("9000000504",)
