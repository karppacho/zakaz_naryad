import asyncio
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO

import pytest
from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from zakaz import drivematics_sync as sync
from zakaz.drivematics_roster import approve_roster
from zakaz.drivematics_store import DrivematicsBase, DrivematicsReadingRow, DrivematicsReportRow
from zakaz.drivematics_xlsx import read_report
from zakaz.one_c_worker import OneCReadError

FILENAME = "cars_1796194800000.xlsx"
YESTERDAY = "cars_1796108400000.xlsx"
VIN = "JH4KA8260MC000001"
OTHER_VIN = "XTA219010B0001234"
DAY = 24 * 60 * 60
RETRY = 5 * 60
LATE_START = 4 * 60 * 60 + 8 * 60


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = datetime(2026, 12, 2, 7, tzinfo=UTC).timestamp()

    def timestamp():
        return now

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(sync, "time", timestamp)
    return timestamp, advance


def _report(mileage=1234, *, second_vin=None):
    workbook = Workbook()
    workbook.active.append(["VIN", "Пробег"])
    workbook.active.append([VIN, mileage])
    if second_vin is not None:
        workbook.active.append([second_vin, 1234])
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def _create_database(database):
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(DrivematicsBase.metadata.create_all)
    finally:
        await engine.dispose()


class _Reader:
    def __init__(self, *results):
        self.results = iter(results)
        self.calls = 0

    async def export_drivematics(self):
        self.calls += 1
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result


def _paths(database):
    archive = database.parent / "drivematics-reports"
    return archive / "pending" / FILENAME, archive / FILENAME


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wait", "start_date"),
    [(1, None), (16 * 60 * 60, date(2026, 12, 2))],
    ids=["just-before-10", "enabled-at-18-day-before"],
)
async def test_waits_until_10_moscow_before_first_export(
    tmp_path, monkeypatch, clock, wait, start_date
):
    database = tmp_path / "pilot.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(DrivematicsBase.metadata.create_all)
    finally:
        await engine.dispose()
    reader = _Reader(RuntimeError("site unavailable"))
    _, advance = clock
    advance(-wait)
    delays = []

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 1:
            assert reader.calls == 0
            advance(delay)
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database, start_date=start_date)

    assert delays == [wait, RETRY]
    assert reader.calls == 1


@pytest.mark.asyncio
async def test_database_failure_retries_pending_before_fetching_again(tmp_path, monkeypatch, clock):
    database = tmp_path / "pilot.sqlite3"
    pending, archived = _paths(database)
    content = _report()
    reader = _Reader((FILENAME, content))
    delays = []
    imports = []
    _, advance = clock
    await _create_database(database)
    commit = sync.import_report

    async def fake_import(report, target, exported_at):
        assert report == pending and target == database
        assert report.read_bytes() == content
        assert int(exported_at.timestamp() * 1000) == 1796194800000
        imports.append(report)
        if len(imports) == 1:
            raise OSError("database busy")
        await commit(report, target, exported_at)

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 1:
            assert pending.read_bytes() == content and not archived.exists()
            advance(delay)
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(sync, "import_report", fake_import)
    monkeypatch.setattr(sync, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)

    assert delays == [RETRY, DAY - RETRY]
    assert reader.calls == 1 and len(imports) == 2
    assert archived.read_bytes() == content and not pending.exists()


@pytest.mark.asyncio
async def test_staging_failure_retries_downloaded_bytes_without_fetching_again(
    tmp_path, monkeypatch, clock
):
    database = tmp_path / "pilot.sqlite3"
    pending, archived = _paths(database)
    content = _report()
    reader = _Reader((FILENAME, content))
    _, advance = clock
    stage_report = sync._stage_report
    writes = []
    delays = []
    await _create_database(database)
    commit = sync.import_report

    def stage(archive, filename, received):
        writes.append((filename, received))
        if len(writes) == 1:
            raise OSError("temporary local write error")
        return stage_report(archive, filename, received)

    async def fake_import(report, target, exported_at):
        assert report == pending and report.read_bytes() == content and target == database
        await commit(report, target, exported_at)

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 1:
            assert not pending.exists() and not archived.exists()
            advance(delay)
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(sync, "_stage_report", stage)
    monkeypatch.setattr(sync, "import_report", fake_import)
    monkeypatch.setattr(sync, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)

    assert delays == [RETRY, DAY - RETRY]
    assert writes == [(FILENAME, content), (FILENAME, content)]
    assert reader.calls == 1
    assert archived.read_bytes() == content and not pending.exists()


@pytest.mark.asyncio
async def test_cancelled_import_is_replayed_on_restart_then_fresh_export_is_collected(
    tmp_path, monkeypatch, clock
):
    database = tmp_path / "pilot.sqlite3"
    pending, archived = _paths(database)
    pending, archived = pending.with_name(YESTERDAY), archived.with_name(YESTERDAY)
    content = _report()
    first_reader = _Reader((YESTERDAY, content))
    await _create_database(database)
    commit = sync.import_report
    entered_import = asyncio.Event()
    _, advance = clock
    advance(-DAY)

    async def interrupted(report, target, exported_at):
        entered_import.set()
        await asyncio.Future()

    monkeypatch.setattr(sync, "import_report", interrupted)
    task = asyncio.create_task(sync.drivematics_sync_loop(first_reader, database))
    try:
        await asyncio.wait_for(entered_import.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert pending.read_bytes() == content and not archived.exists()
    assert first_reader.calls == 1

    first_export_date = date(2026, 12, 2)
    wait = 16 * 60 * 60
    advance(DAY - wait)
    next_filename = FILENAME
    restarted_reader = _Reader((next_filename, _report(1240)))
    imported = []

    async def resumed(report, target, exported_at):
        assert target == database
        if report.name == YESTERDAY:
            assert restarted_reader.calls == 0
        imported.append(report.name)
        await commit(report, target, exported_at)

    async def stop_before_due(delay):
        assert delay == wait
        assert restarted_reader.calls == 0
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "import_report", resumed)
    monkeypatch.setattr(sync, "sleep", stop_before_due)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(restarted_reader, database, start_date=first_export_date)

    assert imported == [YESTERDAY]
    assert archived.read_bytes() == content and not pending.exists()

    advance(wait)

    async def stop_after_success(delay):
        assert delay == DAY
        assert restarted_reader.calls == 1
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", stop_after_success)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(restarted_reader, database, start_date=first_export_date)

    assert imported == [YESTERDAY, next_filename]
    assert (archived.parent / next_filename).exists()


@pytest.mark.asyncio
async def test_failed_attempts_retry_in_the_same_window_and_preserve_invalid_xlsx(
    tmp_path, monkeypatch, caplog, clock
):
    database = tmp_path / "pilot.sqlite3"
    await _create_database(database)
    content = _report()
    reader = _Reader(
        RuntimeError("secret-credential"),
        (f"../{FILENAME}", content),
        (FILENAME, b"broken"),
        (FILENAME, content),
    )
    delays = []
    _, advance = clock

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 4:
            raise asyncio.CancelledError
        advance(delay)

    monkeypatch.setattr(sync, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)

    assert delays == [RETRY, RETRY, RETRY, DAY - 3 * RETRY]
    assert reader.calls == 4
    _, archived = _paths(database)
    assert archived.read_bytes() == content
    [rejected] = list((archived.parent / "rejected").rglob(FILENAME))
    assert rejected.read_bytes() == b"broken"
    assert "secret-credential" not in caplog.text and VIN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reader_message", "operator_message", "expected_delay"),
    [
        (
            "Завершите вход в Драйвматику в открытом браузере и повторите выгрузку.",
            "Требуется ручной вход в кабинет в рабочем Chrome.",
            RETRY,
        ),
        (
            "1С уже выполняет проверку. Повторите после её завершения.",
            "Рабочий браузер занят.",
            RETRY,
        ),
        (
            "Откройте одну вкладку Драйвматики на странице «Машины».",
            "Откройте одну вкладку «Машины» в рабочем Chrome.",
            RETRY,
        ),
        (
            "Неожиданный сбой с secret-credential",
            "сбой на этапе «получение отчёта из браузера»",
            RETRY,
        ),
    ],
    ids=["login", "busy", "cars-tab", "unknown"],
)
async def test_reports_only_known_browser_statuses(
    tmp_path, monkeypatch, caplog, reader_message, operator_message, expected_delay
):
    reader = _Reader(OneCReadError(reader_message))

    async def stop_retry(delay):
        assert delay == expected_delay
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", stop_retry)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, tmp_path / "pilot.sqlite3")

    assert operator_message in caplog.text
    assert reader_message not in caplog.text


@pytest.mark.asyncio
async def test_busy_and_failed_site_attempts_are_retried_after_restarting(
    tmp_path, monkeypatch, clock
):
    database = tmp_path / "pilot.sqlite3"
    reader = _Reader(
        OneCReadError("1С уже выполняет проверку. Повторите после её завершения."),
        RuntimeError("site unavailable"),
    )
    _, advance = clock
    delays = []

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 2:
            raise asyncio.CancelledError
        advance(delay)

    monkeypatch.setattr(sync, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)
    assert delays == [RETRY, RETRY]
    assert reader.calls == 2

    advance(RETRY)
    restarted_reader = _Reader(RuntimeError('still unavailable'))

    async def stop_on_same_day(delay):
        assert delay == RETRY
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", stop_on_same_day)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(restarted_reader, database)
    assert restarted_reader.calls == 1


@pytest.mark.asyncio
async def test_parallel_loops_reserve_only_one_browser_attempt(tmp_path, monkeypatch):
    database = tmp_path / "pilot.sqlite3"
    reader = _Reader()
    export_entered = asyncio.Event()

    async def blocked_export():
        reader.calls += 1
        assert reader.calls == 1
        export_entered.set()
        await asyncio.Future()

    async def stop_while_first_is_running(delay):
        assert delay == RETRY
        raise asyncio.CancelledError

    monkeypatch.setattr(reader, "export_drivematics", blocked_export)
    monkeypatch.setattr(sync, "sleep", stop_while_first_is_running)
    first_loop = asyncio.create_task(sync.drivematics_sync_loop(reader, database))
    try:
        await asyncio.wait_for(export_entered.wait(), timeout=5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sync.drivematics_sync_loop(reader, database), timeout=5)
        assert reader.calls == 1
    finally:
        first_loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_loop


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_location", ["confirmed-in-database", "archive-only"])
@pytest.mark.parametrize(
    ("snapshot_offset", "expected_calls"),
    [(-DAY + LATE_START, 1), (-RETRY, 1), (0, 0), (DAY, 1)],
    ids=["yesterday-1408", "before-10", "today-10", "future-date"],
)
async def test_only_snapshot_in_todays_slot_defers_browser_attempt(
    tmp_path, monkeypatch, clock, snapshot_location, snapshot_offset, expected_calls
):
    database = tmp_path / "pilot.sqlite3"
    timestamp, _ = clock
    exported_at = datetime.fromtimestamp(timestamp() + snapshot_offset, tz=UTC)
    filename = f"cars_{int(exported_at.timestamp() * 1000)}.xlsx"
    report = tmp_path / filename
    report.write_bytes(_report())
    if snapshot_location == "confirmed-in-database":
        engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(DrivematicsBase.metadata.create_all)
            await sync.import_report(report, database, exported_at)
            sync.record_export_receipt(
                database, exported_at, sha256(report.read_bytes()).hexdigest(),
                datetime.fromtimestamp(timestamp(), UTC),
            )
        finally:
            await engine.dispose()
    else:
        _, archived = _paths(database)
        archived.parent.mkdir()
        report.rename(archived.with_name(filename))

    reader = _Reader(RuntimeError("site unavailable"))

    if snapshot_location == "archive-only":
        expected_calls = 1

    async def stop_before_next_slot(delay):
        assert delay == (RETRY if expected_calls else DAY)
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", stop_before_next_slot)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)
    assert reader.calls == expected_calls


@pytest.mark.asyncio
async def test_conflicting_archived_filename_is_preserved(tmp_path, monkeypatch):
    database = tmp_path / "pilot.sqlite3"
    pending, archived = _paths(database)
    archived.parent.mkdir()
    original = _report()
    archived.write_bytes(original)
    different = _report(5678)
    reader = _Reader((FILENAME, different))

    async def unexpected_import(*_args):
        pytest.fail("a conflicting export must not be imported")

    async def stop_retry(delay):
        assert delay == RETRY
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "import_report", unexpected_import)
    monkeypatch.setattr(sync, "sleep", stop_retry)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)

    assert archived.read_bytes() == original and not pending.exists()
    rejected = list((archived.parent / "rejected").rglob(FILENAME))
    assert len(rejected) == 1 and rejected[0].read_bytes() == different


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected_reason", ["invalid", "archive_conflict", "database_conflict"])
async def test_bad_pending_is_preserved_separately_and_does_not_block_other_exports(
    tmp_path, monkeypatch, rejected_reason
):
    database = tmp_path / "pilot.sqlite3"
    pending, archived = _paths(database)
    pending.parent.mkdir(parents=True)
    rejected_content = b"damaged xlsx" if rejected_reason == "invalid" else _report()
    pending.write_bytes(rejected_content)
    if rejected_reason == "archive_conflict":
        existing_archive = _report(2001)
        archived.write_bytes(existing_archive)

    next_filename = "cars_1796126933914.xlsx"
    fresh_filename = "cars_1796130533914.xlsx"
    (pending.parent / next_filename).write_bytes(_report(2002))
    reader = _Reader((fresh_filename, _report(2003)))
    imported = []

    async def fake_import(report, target, exported_at):
        if report.name == FILENAME:
            assert rejected_reason != "archive_conflict"
            if rejected_reason == "database_conflict":
                raise ValueError("different checksum")
        read_report(report.read_bytes())
        imported.append(report.name)

    async def stop_after_success(delay):
        assert delay == RETRY
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "import_report", fake_import)
    monkeypatch.setattr(sync, "sleep", stop_after_success)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)

    rejected = list((archived.parent / "rejected").rglob(FILENAME))
    assert len(rejected) == 1 and rejected[0].read_bytes() == rejected_content
    assert not list(pending.parent.iterdir())
    assert imported == [next_filename, fresh_filename]
    assert reader.calls == 1
    if rejected_reason == "archive_conflict":
        assert archived.read_bytes() == existing_archive


@pytest.mark.asyncio
async def test_archive_failure_after_commit_is_recovered_without_redownloading(
    tmp_path, monkeypatch, clock
):
    database = tmp_path / "pilot.sqlite3"
    pending, archived = _paths(database)
    content = _report()
    reader = _Reader((FILENAME, content))
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    archive_report = sync._archive_report
    import_report = sync.import_report
    statuses = []
    delays = []
    _, advance = clock

    async def record_import(*args):
        result = await import_report(*args)
        statuses.append(result["status"])

    def interrupt_archive(report, target):
        if len(statuses) == 1:
            raise OSError("archive busy after SQLite commit")
        archive_report(report, target)

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 2:
            raise asyncio.CancelledError
        advance(delay)

    monkeypatch.setattr(sync, "import_report", record_import)
    monkeypatch.setattr(sync, "_archive_report", interrupt_archive)
    monkeypatch.setattr(sync, "sleep", pause)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(DrivematicsBase.metadata.create_all)
        with pytest.raises(asyncio.CancelledError):
            await sync.drivematics_sync_loop(reader, database)
        async with engine.connect() as conn:
            assert await conn.scalar(select(func.count()).select_from(DrivematicsReportRow)) == 1
            assert await conn.scalar(select(func.count()).select_from(DrivematicsReadingRow)) == 1
    finally:
        await engine.dispose()

    assert statuses == ["imported", "already_imported"]
    assert delays == [RETRY, DAY - RETRY]
    assert reader.calls == 1
    assert archived.read_bytes() == content and not pending.exists()


@pytest.mark.asyncio
async def test_repeated_archived_export_restores_missing_snapshot_in_replaced_database(
    tmp_path, monkeypatch
):
    database = tmp_path / "restored.sqlite3"
    pending, archived = _paths(database)
    archived.parent.mkdir()
    content = _report()
    archived.write_bytes(content)
    reader = _Reader((FILENAME, content))
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")

    async def stop_after_success(delay):
        assert delay == DAY
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", stop_after_success)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(DrivematicsBase.metadata.create_all)
        with pytest.raises(asyncio.CancelledError):
            await sync.drivematics_sync_loop(reader, database)
        async with engine.connect() as conn:
            assert await conn.scalar(select(DrivematicsReadingRow.mileage_km)) == 1234
    finally:
        await engine.dispose()

    assert archived.read_bytes() == content and not pending.exists()

@pytest.mark.asyncio
async def test_partial_report_retries_until_one_report_covers_roster(tmp_path, monkeypatch, clock):
    database = tmp_path / "pilot.sqlite3"
    await _create_database(database)
    now, advance = clock
    slot = datetime.fromtimestamp(now(), UTC)
    approve_roster(database, [VIN, OTHER_VIN], slot.date(), 0, "Confirmed", confirmed_at=slot)
    next_filename = f"cars_{int((slot + timedelta(minutes=5)).timestamp() * 1000)}.xlsx"
    reader = _Reader((FILENAME, _report()), (next_filename, _report(second_vin=OTHER_VIN)))
    delays = []

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 2:
            raise asyncio.CancelledError
        advance(delay)

    monkeypatch.setattr(sync, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)

    assert reader.calls == 2
    assert delays == [RETRY, DAY - RETRY]
    archive = sync.archive_directory(database)
    assert {p.name for p in archive.glob("*.xlsx")} == {FILENAME, next_filename}


@pytest.mark.asyncio
async def test_retry_reservation_does_not_open_browser_at_or_after_deadline(tmp_path, monkeypatch, clock):
    database = tmp_path / "pilot.sqlite3"
    _, advance = clock
    advance(29 * 60)
    reader = _Reader(RuntimeError("unavailable"))
    delays = []

    async def pause(delay):
        delays.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)
    assert reader.calls == 1
    assert delays == [DAY - 29 * 60]
    advance(60)

    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)
    assert reader.calls == 1
    assert delays[-1] == DAY - 30 * 60

@pytest.mark.asyncio
async def test_attempt_started_before_cutoff_preserves_late_file(tmp_path, monkeypatch, clock):
    database = tmp_path / "pilot.sqlite3"
    await _create_database(database)
    now, advance = clock
    advance(29 * 60)
    stamp = datetime.fromtimestamp(now(), UTC)
    filename = f"cars_{int(stamp.timestamp() * 1000)}.xlsx"
    content = _report()

    async def download():
        advance(61)
        return filename, content

    async def pause(delay):
        assert delay == DAY - 30 * 60 - 1
        raise asyncio.CancelledError

    monkeypatch.setattr(sync, "sleep", pause)
    reader = _Reader()
    monkeypatch.setattr(reader, "export_drivematics", download)
    with pytest.raises(asyncio.CancelledError):
        await sync.drivematics_sync_loop(reader, database)

    assert (sync.archive_directory(database) / filename).read_bytes() == content
    assert sync.report_receipts(database, stamp + timedelta(minutes=1)) == set()
    assert sync.report_receipts(database, stamp + timedelta(minutes=2)) == {
        (stamp, sha256(content).hexdigest())
    }
