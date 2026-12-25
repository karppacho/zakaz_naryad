"""Reconciliation, retention and migration of the local 1C cache."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.fleet_store import HistoryStore, PdfStorageUnavailable
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.one_c_worker import HistoryOrderDocument
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument
from zakaz.storage import Base, FleetOrderRow, FleetVehicleRow

PLATE = "А123ВС77"
ORDER = OrderCandidate("00606", "05.11.2026 08:45:30", PLATE, 10000, ("ТО",), Decimal("2500"), "Осмотр")


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield HistoryStore(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


def form(order=ORDER):
    pytest.importorskip("pypdf")
    from test_one_c_pdf import printed_form

    pdf = printed_form(f"ЗАКАЗ-НАРЯД № {order.number} от {order.date.split()[0]}", f"Гос. №: {order.plate}")
    snapshot = OneCSnapshot(document=SnapshotDocument(number=order.number, date=order.date),
                            vehicle_display=order.plate, plate=order.plate, mileage=order.mileage)
    return HistoryOrderDocument(snapshot, pdf)


def form_with_vin(order, vin):
    from test_one_c_pdf import printed_form

    pdf = printed_form(f"ЗАКАЗ-НАРЯД № {order.number} от {order.date.split()[0]}",
                       f"Гос. №: {order.plate}", f"VIN : {vin}", "Перечень работ")
    return replace(form(order), pdf=pdf)


async def stored_vin(store, order=ORDER):
    async with store.sessions() as session:
        return (await session.execute(select(FleetOrderRow.vin, FleetOrderRow.vin_conflict)
                                      .where(FleetOrderRow.plate == order.plate, FleetOrderRow.number == order.number,
                                             FleetOrderRow.order_date == order.date))).one()


async def test_vin_follows_its_order_through_reconciliation_and_pdf_retention(store):
    vin, other_vin = "XTA219010B0001234", "XWEHN512BK0001234"
    other = replace(ORDER, number="00087", vin=other_vin)
    await store.save_history(PLATE, (ORDER, other))
    assert await store.save_document(ORDER, form_with_vin(ORDER, vin))
    await store.save_register((ORDER, replace(other, vin=None)), (PLATE,), started_at=datetime.now(timezone.utc))
    stored = {o.number: o.vin for o in await store.history(PLATE)}
    assert stored == {ORDER.number: vin, other.number: other_vin}
    assert await store.prune_expired(datetime.now(timezone.utc) + timedelta(days=200)) == 1
    corrected = replace(ORDER, reason="Корректировка работ")
    await store.save_history(PLATE, (corrected, other))
    assert (await store.history(PLATE))[0].vin == vin
    assert await store.document(corrected) is None
    # Incompatible sources on the same order invalidate the old print and need review.
    assert await store.save_document(corrected, form_with_vin(corrected, vin))
    replaced = replace(corrected, vin=other_vin)
    await store.save_history(PLATE, (replaced, other))
    assert await store.document(replaced) is None
    assert (await store.history(PLATE))[0].vin is None
    assert await stored_vin(store) == (None, True)


async def test_vin_from_verified_snapshot_without_pdf_and_damaged_or_stale_evidence(store):
    vin, other_vin = "XTA219010B0001234", "XWEHN512BK0001234"
    now = datetime.now(timezone.utc)
    await store.save_history(PLATE, (ORDER,), started_at=now)
    snapshot = form(ORDER).snapshot.model_copy(update={"vin": vin})
    await store.save_snapshot(ORDER, snapshot, started_at=now)
    assert (await store.history(PLATE))[0].vin is None
    await store.save_snapshot(ORDER, snapshot.model_copy(update={"source_identity_verified": True}), started_at=now)
    assert (await store.history(PLATE))[0].vin == vin
    other = replace(ORDER, number="another")
    assert not await store.save_document(ORDER, replace(form(ORDER), pdf=form_with_vin(other, other_vin).pdf))
    await store.save_history(PLATE, (replace(ORDER, vin=other_vin),), started_at=now + timedelta(minutes=1))
    assert not await store.save_document(ORDER, form_with_vin(ORDER, vin), started_at=now)
    assert await stored_vin(store) == (None, True)
    conflict = replace(form_with_vin(ORDER, other_vin), snapshot=snapshot)
    assert await store.save_document(ORDER, conflict, started_at=now + timedelta(minutes=2))
    assert await stored_vin(store) == (None, True)


async def test_pdf_prefetch_uses_register_vin_and_keeps_conflict_across_subsequent_reads(store):
    register_vin, printed_vin = "XTA219010B0001234", "XWEHN512BK0001234"
    live = replace(ORDER, vin=register_vin)
    await store.save_history(PLATE, (live,))
    scheduled = (await store.prefetch_rows())[0][0]
    assert scheduled.vin == register_vin
    assert await store.save_document(scheduled, form_with_vin(ORDER, printed_vin))
    assert await stored_vin(store) == (None, True)

    await store.save_register((live,), (PLATE,), started_at=datetime.now(timezone.utc))
    assert await store.document(live) is None
    assert await store.save_document(ORDER, form_with_vin(ORDER, register_vin))
    assert await stored_vin(store) == (None, True)
    assert (await store.prefetch_rows())[0][0].vin is None


async def test_xls_import_during_pdf_fetch_is_compared_at_commit(store):
    from zakaz.catalog import HistoryEntry, HistorySnapshot
    from zakaz.order_vin_import import import_order_vins

    await store.save_history(PLATE, (ORDER,))
    scheduled = (await store.prefetch_rows())[0][0]
    started = datetime.now(timezone.utc)
    entry = HistoryEntry(document_date=ORDER.date, number=ORDER.number, plate=PLATE, model="",
                         vin="XTA219010B0001234", mileage=ORDER.mileage, reason="", repair_types="",
                         completed_at="", display_reference="")
    exported = HistorySnapshot(source_sha256="fixture", entries=[entry])
    assert (await import_order_vins(store.sessions, exported)).added == 1
    assert await store.save_document(scheduled, form_with_vin(ORDER, "XWEHN512BK0001234"), started_at=started)
    assert await stored_vin(store) == (None, True)
    assert (await import_order_vins(store.sessions, exported)).added == 0
    assert await stored_vin(store) == (None, True)


@pytest.mark.parametrize("cached_print", [False, True])
async def test_earlier_register_and_pdf_do_not_undo_a_later_verified_vin_snapshot(store, cached_print):
    vin, other = "XTA219010B0001234", "XWEHN512BK0001234"
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    await store.save_history(PLATE, (ORDER,), started_at=started)
    if cached_print:
        assert await store.save_document(ORDER, form(), started_at=started)
    known = form().snapshot.model_copy(update={"vin": vin, "source_identity_verified": True})
    await store.save_snapshot(ORDER, known, started_at=started + timedelta(minutes=2))
    earlier = started + timedelta(minutes=1)
    assert not await store.save_document(ORDER, form_with_vin(ORDER, other), started_at=earlier)
    await store.save_register((replace(ORDER, vin=other),), (PLATE,), started_at=earlier)
    assert await stored_vin(store) == (vin, False)
    if cached_print:
        assert (await store.document(ORDER)).checked_at == started


async def test_concurrent_prints_of_the_same_order_cannot_choose_conflicting_vins(store):
    await store.save_history(PLATE, (ORDER,))
    stamp = datetime.now(timezone.utc)
    prints = [form_with_vin(ORDER, vin) for vin in ("XTA219010B0001234", "XWEHN512BK0001234")]
    assert all(await asyncio.gather(*(store.save_document(ORDER, document, started_at=stamp) for document in prints)))
    assert await stored_vin(store) == (None, True)


@pytest.mark.parametrize("register_matches", [True, False])
async def test_first_register_vin_is_checked_against_pre_migration_pdf(store, register_matches):
    printed_vin = "XTA219010B0001234"
    await store.save_history(PLATE, (ORDER,))
    document = form_with_vin(ORDER, printed_vin)
    assert await store.save_document(ORDER, document)
    async with store.sessions.begin() as session:
        await session.execute(update(FleetOrderRow).values(vin=None, snapshot=document.snapshot.model_dump(mode="json")))

    live = replace(ORDER, vin=printed_vin if register_matches else "XWEHN512BK0001234")
    await store.save_register((live,), (PLATE,), started_at=datetime.now(timezone.utc))
    if register_matches:
        assert await stored_vin(store) == (printed_vin, False)
        assert (await store.document(live)).pdf == document.pdf
    else:
        assert await stored_vin(store) == (None, True)
        assert await store.document(live) is None
        assert await store.document(ORDER) is None


async def test_backfill_of_pre_vin_rows_is_idempotent(store):
    from zakaz.order_vin_sync import backfill_cached_order_vins

    vin = "XTA219010B0001234"
    old = replace(ORDER, number="00008")
    await store.save_history(PLATE, (ORDER, old))
    assert await store.save_document(ORDER, form_with_vin(ORDER, vin))
    async with store.sessions.begin() as session:
        await session.execute(update(FleetOrderRow).values(vin=None))
    first = await backfill_cached_order_vins(store)
    assert (first.checked, first.added, first.conflicts, first.unreadable) == (1, 1, 0, 0)
    assert (await backfill_cached_order_vins(store)).checked == 0
    assert {o.number: o.vin for o in await store.history(PLATE)} == {ORDER.number: vin, old.number: None}


async def test_background_pdf_window_includes_bounds_and_legacy_date_formats(store):
    dates = ("18.08.2026", "19.08.2026 0:12:34", "1.9.2026", "19.11.2026", "20.11.2026")
    orders = tuple(replace(ORDER, number=str(i), date=value) for i, value in enumerate(dates))
    await store.save_history(PLATE, orders)
    rows = await store.prefetch_rows(since=date(2026, 8, 19), through=date(2026, 11, 19))
    assert {order for order, stamp in rows if stamp is None} == set(orders[1:4])
    assert len(await store.prefetch_rows()) == len(orders)


async def test_automatic_pdf_checks_local_db_volume_before_writing(store, tmp_path, monkeypatch):
    def disk_usage(path):
        assert path == tmp_path
        return SimpleNamespace(free=65 * 1024 * 1024)

    monkeypatch.setattr("zakaz.fleet_store.shutil.disk_usage", disk_usage)
    await store.require_pdf_space(32 * 1024)
    with pytest.raises(PdfStorageUnavailable):
        await store.require_pdf_space(1024 * 1024)


async def test_global_register_is_atomic_authoritative_and_preserves_newer_reads(store):
    now = datetime.now(timezone.utc)
    earlier = now - timedelta(days=1)
    later = now + timedelta(seconds=1)
    other = replace(ORDER, plate="М501ОТ797")
    outside = replace(ORDER, plate="В444КЕ77")
    await store.save_history(other.plate, (other,), started_at=earlier)
    await store.save_register((ORDER, outside), (PLATE, "В777ХК50"), started_at=now,
                              confirmed_missing=frozenset({(other.plate, other.number, other.date)}))
    assert await store.register_time() == now
    assert await store.history_with_time("В777ХК50") == ((), now)
    assert await store.history_with_time(other.plate) == ((), now)
    assert await store.history_with_time(outside.plate) == ((outside,), now)
    await store.save_document(ORDER, form(), started_at=now)
    assert (await store.document(ORDER)).checked_at == now
    # Confirmation of an unchanged row preserves the verified file and its own date.
    await store.save_register((ORDER, outside), (PLATE,), started_at=now)
    assert (await store.document(ORDER)).checked_at == now
    with pytest.raises(ValueError):
        await store.save_register((ORDER, ORDER), (PLATE,), started_at=later)
    assert await store.register_time() == now and await store.history(outside.plate) == (outside,)
    new = replace(ORDER, reason="Уточнено")
    await store.save_history(PLATE, (new,), started_at=later)
    await store.save_register((), (PLATE,), started_at=now,
                              confirmed_missing=frozenset({(outside.plate, outside.number, outside.date)}))
    assert await store.history_with_time(PLATE) == ((new,), later)
    assert await store.history_with_time(outside.plate) == ((), now)
    await store.save_register((outside,), (), started_at=earlier)
    assert await store.history(outside.plate) == () and await store.register_time() == now


async def test_complete_catalogue_is_distinct_from_partial_and_empty_histories(store):
    assert await store.search_plates("123") is None
    assert await store.history(PLATE) is None
    await store.save_history(PLATE, ())
    assert await store.history(PLATE) == ()
    assert await store.history_time(PLATE)
    assert await store.search_plates("123") is None
    current = (FleetVehicle("01", PLATE, "A", "1111111111"),
               FleetVehicle("02", "A123BC77", "A", ""),
               FleetVehicle("03", "К123АР123", "A", "3333333333"),
               FleetVehicle("04", "A-723-QF", "A", ""),
               FleetVehicle("05", "", "A", ""))
    archive = replace(ORDER, plate="В123ТТ99")
    stamp = datetime.now(timezone.utc)
    await store.replace_fleet((FleetVehicle("legacy", "Р123АМ77"),))
    await store.save_register((archive,), (), started_at=stamp)
    assert await store.search_plates_with_coverage("123") == ((archive.plate,), False)
    await store.replace_current_fleet(current, started_at=stamp)
    assert await store.search_plates("123") == (PLATE, archive.plate, "К123АР123")
    assert await store.search_plates("a123") == (PLATE,)
    assert await store.search_plates("A123BC77") == (PLATE,)
    assert await store.search_plates("723") == ()
    await store.replace_current_fleet(current[2:3], started_at=stamp + timedelta(seconds=1))
    assert await store.search_plates("123") == (archive.plate, "К123АР123")
    async with store.sessions() as session:
        assert tuple(await session.scalars(select(FleetVehicleRow.code))) == ("legacy",)


async def test_uncorroborated_manual_register_preserves_missing_files_and_merges_new_headers(store):
    old = datetime.now(timezone.utc) - timedelta(days=1)
    stamp = datetime.now(timezone.utc)
    addition = replace(ORDER, number="ADDED-2")
    assert await store.save_register((ORDER,), (PLATE,), started_at=old)
    await store.save_document(ORDER, form(), started_at=old)
    assert not await store.save_register((addition,), (PLATE,), started_at=stamp)
    assert await store.history_time(PLATE) == old
    assert set(await store.history(PLATE)) == {ORDER, addition}
    assert (await store.document(ORDER)).checked_at == old
    assert await store.register_time() == old
    assert await store.register_time(require_complete=True) is None
    # A read that started before the mixed pass cannot replace its additions.
    await store.save_history(PLATE, (ORDER,), started_at=old + timedelta(seconds=5))
    assert set(await store.history(PLATE)) == {ORDER, addition}


async def test_history_sorts_and_reconciles_changes_and_rejects_stale_read(store):
    older = replace(ORDER, number="005", date="10.10.2026")
    newer = replace(ORDER, number="008", date="02.12.2026")
    started = datetime(2026, 12, 3, tzinfo=timezone.utc)
    await store.save_history(PLATE, (older, ORDER, newer), started_at=started)
    assert await store.history(PLATE) == (newer, ORDER, older)
    assert await store.history_time(PLATE) == started
    await store.save_history(PLATE, (ORDER,), started_at=started - timedelta(seconds=1))
    assert len(await store.history(PLATE)) == 3
    with pytest.raises(ValueError):
        await store.save_history(PLATE, (ORDER, ORDER))
    await store.save_history(PLATE, (newer, older), started_at=started + timedelta(seconds=1))
    assert await store.history(PLATE) == (newer, older)


async def test_pdf_guarded_against_changed_fields_partial_export_and_competing_refresh(store):
    original = form()
    stamp = datetime.now(timezone.utc)
    await store.save_history(PLATE, (ORDER,))
    assert await store.save_document(ORDER, original, started_at=stamp)
    assert await store.document(ORDER) == original
    # Re-fetching the same list must preserve a good PDF, including under concurrency.
    await asyncio.gather(store.save_history(PLATE, (ORDER,)), store.save_history(PLATE, (ORDER,)))
    assert await store.document_times(PLATE) == {(ORDER.number, ORDER.date): stamp}
    wrong = form(replace(ORDER, number="wrong"))
    for unverified in (replace(original, pdf=None), replace(original, pdf=wrong.pdf), wrong):
        assert not await store.save_document(ORDER, unverified)
    assert not await store.save_document(ORDER, original, started_at=stamp - timedelta(seconds=1))
    assert await store.document_time(ORDER) == stamp
    changed = replace(ORDER, reason="Диагностика")
    # reason has compare=False for choosing a browser row, but invalidates an archive.
    await store.save_history(PLATE, (changed,))
    assert (await store.history(PLATE))[0].reason == changed.reason
    assert await store.document(changed) is None
    assert not await store.save_document(ORDER, original)
    assert await store.save_document(changed, original)
    assert await store.document(ORDER) is None
    assert await store.document(changed) == original
    await store.save_history(PLATE, ())
    assert not await store.save_document(changed, original)
    assert await store.document(changed) is None


async def test_pdf_lifetime_is_six_calendar_months_and_blob_is_purged(store, monkeypatch, tmp_path):
    stamp = datetime(2026, 8, 31, 12, tzinfo=timezone.utc)
    formed = stamp
    monkeypatch.setattr("zakaz.fleet_store.utcnow", lambda: stamp)
    await store.save_history(PLATE, (ORDER,))
    document = form()
    marker = b"zakaz-print-form-retention-marker-897"
    head, delimiter, tail = document.pdf.rpartition(b"startxref")
    document = replace(document, pdf=head + b"%" + marker * 1000 + b"\n" + delimiter + tail)
    assert await store.save_document(ORDER, document)
    assert marker in (tmp_path / "test.db").read_bytes()
    stamp = datetime(2027, 2, 28, 11, 59, tzinfo=timezone.utc)
    assert await store.document(ORDER)
    stamp += timedelta(minutes=1)
    assert await store.document(ORDER) is None
    assert await store.document_time(ORDER) is None
    assert await store.document_times(PLATE) == {}
    assert await store.prune_expired() == 1
    assert await store.prune_expired() == 0
    assert marker not in (tmp_path / "test.db").read_bytes()
    async with store.sessions() as session:
        assert (await session.execute(select(FleetOrderRow.pdf))).one() == (None,)
    assert await store.snapshot(ORDER) == (form().snapshot, formed)
    assert await store.history(PLATE) == (ORDER,)


async def test_schedule_persists_first_due_date_and_latest_success(store):
    day = date(2026, 11, 19)
    assert await store.last_sync_day() is None
    assert await store.scheduled_from(day) == day
    assert await store.scheduled_from(day + timedelta(days=5)) == day
    await store.set_sync_day(day)
    await store.set_sync_day(day - timedelta(days=1))
    assert await store.last_sync_day() == day


def test_migration_round_trip_preserves_existing_data(tmp_path):
    root = Path(__file__).resolve().parents[1]
    db = tmp_path / "migrated.db"
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{db}"),
                             configure_logger=False)
    command.upgrade(config, "0001")
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO service_meta VALUES ('some_existing_key', 'preserve')")
    command.upgrade(config, "head")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (ScriptDirectory.from_config(config).get_current_head(),)
        conn.execute("INSERT INTO service_meta VALUES ('fleet.catalogue_at','initial')")
        conn.execute("INSERT INTO fleet_vehicles VALUES ('05','foreign','model',NULL)")
    command.downgrade(config, "0001")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT key,value FROM service_meta").fetchall() == [("some_existing_key", "preserve")]
        assert conn.execute("SELECT name FROM sqlite_master WHERE name IN "
                            "('fleet_vehicles','fleet_orders','vehicle_histories')").fetchall() == []
    command.upgrade(config, "head")
