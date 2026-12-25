"""Check that the spreadsheet draws from a fresh and complete local index."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.fleet_store import _REGISTER_ATTEMPT, HistoryStore
from zakaz.maintenance import repair_export_loop
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.repair_export import RepairExport, load_repair_export
from zakaz.storage import Base, ServiceMeta

START = datetime(2026, 11, 20, 19, tzinfo=UTC)
PLATE = "А123ВС77"
AMBIGUOUS = "М501ОТ797"
NO_MODEL = "Т321ТТ77"
ORDER = OrderCandidate("00606", "05.11.2026 8:45:30", PLATE, total=Decimal("0.00"), reason="Замена масла")


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield HistoryStore(async_sessionmaker(engine)), engine
    finally:
        await engine.dispose()


async def catalogue(store, *, checked_at=START):
    await store.replace_current_fleet((
        FleetVehicle("a", PLATE, "Lada Vesta", "1100000001"),
        FleetVehicle("a1", PLATE, "Lada Vesta ", "1100000002"),
        FleetVehicle("b", AMBIGUOUS, "Exeed LX", "1100000003"),
        FleetVehicle("b1", AMBIGUOUS, "Exeed TXL", "1100000004"),
    ), started_at=checked_at)


async def test_export_holds_one_read_snapshot_and_preserves_distinct_orders(database):
    store, engine = database
    await catalogue(store)
    await store.replace_fleet((FleetVehicle("legacy-only", NO_MODEL, "Historical only"),
                               FleetVehicle("legacy", PLATE, "Historical model")))
    checked = START + timedelta(minutes=2)
    other = replace(ORDER, plate=AMBIGUOUS, date="19.11.2026", number="2", total=None, reason=None)
    no_model = replace(ORDER, plate=NO_MODEL, date="20.11.2026 9:05:15", number="3", total=Decimal("1250.56"))
    await store.save_register((ORDER, replace(ORDER, number="2"), other, no_model), (), started_at=checked)
    reads = []

    def record_query(_connection, _cursor, statement, *_args):
        reads.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record_query)
    result = await load_repair_export(store, since=START)
    assert len(reads) == 1
    assert result == RepairExport(checked, (
        (date(2026, 11, 20), NO_MODEL, "", "Замена масла", Decimal("1250.56")),
        (date(2026, 11, 19), AMBIGUOUS, "", "", None),
        (date(2026, 11, 5), PLATE, "Lada Vesta", "Замена масла", Decimal("0.00")),
        (date(2026, 11, 5), PLATE, "Lada Vesta", "Замена масла", Decimal("0.00")),
    ))


async def test_export_rejects_stale_and_unpaired_catalogue(database, monkeypatch):
    store, _ = database
    assert await load_repair_export(store, since=START) is None
    checked = START + timedelta(minutes=1)
    await store.save_register((ORDER,), (), started_at=checked)
    monkeypatch.setattr("zakaz.fleet_store.utcnow", lambda: START)
    await store.replace_fleet((FleetVehicle("old", PLATE, "Historical model"),))
    assert await load_repair_export(store, since=START) is None
    await catalogue(store, checked_at=START - timedelta(days=1))
    assert await load_repair_export(store, since=START) is None
    await catalogue(store, checked_at=checked + timedelta(minutes=1))
    assert await load_repair_export(store, since=START) is None
    await store.save_register((ORDER,), (), started_at=checked + timedelta(minutes=2))
    assert await load_repair_export(store, since=START) is not None


async def test_unconfirmed_attempt_does_not_replace_verified_sheet(database):
    store, _ = database
    await catalogue(store)
    checked = START + timedelta(minutes=1)
    await store.save_register((ORDER,), (), started_at=checked)
    next_check = checked + timedelta(minutes=1)
    assert not await store.save_register((), (), started_at=next_check, consistent=False)
    assert await load_repair_export(store, since=START) is None
    await store.save_register((ORDER,), (), started_at=next_check)
    async with store.sessions.begin() as session:
        await session.execute(update(ServiceMeta).where(ServiceMeta.key == _REGISTER_ATTEMPT)
                              .values(value=(next_check + timedelta(seconds=1)).isoformat()))
    assert await load_repair_export(store, since=START) is None


async def test_partial_per_plate_fallback_delays_export_of_globally_checked_register(database):
    store, _ = database
    await catalogue(store)
    checked = START + timedelta(minutes=1)
    await store.save_register((ORDER,), (), started_at=checked)
    await store.save_history(PLATE, (), started_at=checked + timedelta(minutes=1), preserve_missing=True)
    assert await load_repair_export(store, since=START) is None


async def test_verified_empty_register_can_clear_managed_sheet(database):
    store, _ = database
    await catalogue(store)
    await store.save_register((), (PLATE,), started_at=START)
    assert await load_repair_export(store, since=START) == RepairExport(START, ())


async def test_scheduled_export_waits_for_full_check_and_retries_publication(database):
    store, _ = database
    await catalogue(store, checked_at=START - timedelta(days=1))
    await store.save_register((ORDER,), (), started_at=START - timedelta(days=1))
    publisher = SimpleNamespace(spreadsheet_id="sheet-test", publish=AsyncMock(side_effect=[RuntimeError(), None, None]),
                                verify_rows=AsyncMock(side_effect=[RuntimeError(), 1]))
    passes = 0

    async def sleep(delay):
        nonlocal passes
        assert delay == 300
        passes += 1
        if passes == 1:
            publisher.publish.assert_not_awaited()
            await catalogue(store)
            await store.save_register((ORDER,), (), started_at=START + timedelta(minutes=1))
        if passes == 3:
            from zakaz.repair_baseline import baseline_path

            assert not baseline_path(store).exists()
        if passes == 5:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await repair_export_loop(store, publisher, sleep=sleep, clock=lambda: START + timedelta(minutes=5))
    assert publisher.publish.await_count == 3
    assert publisher.verify_rows.await_count == 2
    assert all(call == publisher.publish.await_args
               for call in publisher.publish.await_args_list + publisher.verify_rows.await_args_list)
    assert publisher.publish.await_args.args[0] == (
        (date(2026, 11, 5), PLATE, "Lada Vesta", "Замена масла", Decimal("0.00")),
    )


async def test_archive_reparse_publishes_over_the_last_verified_register(database):
    from zakaz.repair_baseline import baseline_path, load_baseline
    from zakaz.vehicle_attachments import AttachmentLine, AttachmentParse, VehicleAttachmentStore

    store, _ = database
    await catalogue(store)
    await store.save_register((ORDER,), (), started_at=START)
    archive = VehicleAttachmentStore(store.sessions)
    file = dict(vehicle_code="a", source_id="file", registration=PLATE,
                filename="ЗК-100.pdf", content=b"original")
    line = AttachmentLine("work", "Проверка сцепления", Decimal(1), "шт", Decimal(100), Decimal(100))
    parsed = AttachmentParse("parsed", (line,), "100", date(2026, 11, 10), Decimal(100))
    await archive.put(**file, parsed=parsed)
    publisher = SimpleNamespace(spreadsheet_id="test-sheet", publish=AsyncMock(), verify_rows=AsyncMock())
    loops = 0

    async def sleep(_delay):
        nonlocal loops
        loops += 1
        rows = publisher.publish.await_args.args[0]
        if loops == 1:
            assert {r[-1] for r in rows} == {0, 100}
            assert load_baseline(baseline_path(store), spreadsheet_id="test-sheet")[0] == START
            # A newer partial refresh must not leak into a financial report.
            await store.save_history(PLATE, (replace(ORDER, number="01447", total=Decimal(999)),),
                                     started_at=START + timedelta(seconds=30), preserve_missing=True)
            changed_line = replace(line, price=Decimal(120), amount=Decimal(120))
            await archive.put(**file, parsed=replace(parsed, lines=(changed_line,), total=Decimal(120)))
        elif loops == 2:
            assert {r[-1] for r in rows} == {0, 120}
            assert len(rows) == 2 and publisher.publish.await_count == 2
        elif loops == 3:
            assert publisher.publish.await_count == 2
            assert await store.save_register((ORDER, replace(ORDER, number="01447", total=Decimal(999))), (),
                                             started_at=START + timedelta(minutes=2))
        else:
            assert {r[-1] for r in rows} == {0, 999, 120}
            assert publisher.publish.await_count == 3
            assert load_baseline(baseline_path(store), spreadsheet_id="test-sheet")[0] == START + timedelta(minutes=2)
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await repair_export_loop(store, publisher, sleep=sleep, clock=lambda: START + timedelta(minutes=5))


async def test_second_worker_defers_while_another_publisher_owns_the_sqlite_database(database):
    from zakaz.maintenance import _publication_owner
    from zakaz.repair_baseline import baseline_path

    store, _ = database
    path = baseline_path(store)
    publisher = SimpleNamespace(spreadsheet_id="test-sheet", publish=AsyncMock(), verify_rows=AsyncMock())

    async def waiting(delay):
        assert delay == 300
        raise asyncio.CancelledError

    with _publication_owner(path) as first:
        assert first
        with pytest.raises(asyncio.CancelledError):
            await repair_export_loop(store, publisher, sleep=waiting)
        publisher.publish.assert_not_awaited()
    with _publication_owner(path) as next_owner:
        assert next_owner


async def test_restart_uses_saved_register_and_keeps_its_historical_date(database):
    from zakaz.repair_baseline import baseline_path, load_baseline, verify_published_register
    from zakaz.vehicle_attachments import AttachmentLine, AttachmentParse, VehicleAttachmentStore

    store, _ = database
    await catalogue(store)
    await store.save_register((ORDER,), (), started_at=START)
    target = SimpleNamespace(spreadsheet_id="restart-sheet", publish=AsyncMock(), verify_rows=AsyncMock())
    assert await verify_published_register(store, target) == 1
    await store.save_history(PLATE, (replace(ORDER, number="01447", total=Decimal(999)),),
                             started_at=START + timedelta(days=1), preserve_missing=True)
    price = Decimal(100)
    parsed = AttachmentParse("parsed", (AttachmentLine("work", "Замена ремня", Decimal(1), "шт", price, price),),
                             "200", date(2026, 11, 10), price)
    await VehicleAttachmentStore(store.sessions).put(vehicle_code="a", source_id="200", registration=PLATE,
                                                    filename="ЗК-200.pdf", content=b"original", parsed=parsed)

    async def stop(_delay):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await repair_export_loop(store, target, clock=lambda: START + timedelta(days=3), sleep=stop)
    assert [row[-1] for row in target.publish.await_args.args[0]] == [100, 0]
    stamp, orders = load_baseline(baseline_path(store), spreadsheet_id=target.spreadsheet_id)
    assert stamp == START and len(orders) == 1


def test_standalone_worker_starts_with_just_the_report_arguments(tmp_path, monkeypatch):
    import sys

    from zakaz import repair_export_worker

    url = f"sqlite+aiosqlite:///{tmp_path / 'independent.db'}"
    credentials = tmp_path / "service.json"
    target = "standalone-sheet-123456789"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ZAKAZ_ONE_C_READ_ENABLED", "false")
    monkeypatch.setattr(sys, "argv", ["worker", "--database-url", url, "--spreadsheet-id", target,
                                      "--credentials", str(credentials)])
    started = AsyncMock()
    monkeypatch.setattr(repair_export_worker, "repair_export_loop", started)
    repair_export_worker.main()
    started.assert_awaited_once()
    store, publisher = started.await_args.args
    assert store.sessions.kw["bind"].url.database == str(tmp_path / "independent.db")
    assert publisher.spreadsheet_id == target and publisher.credentials_path == credentials
