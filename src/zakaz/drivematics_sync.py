"""Collect Drivematics exports into a selected SQLite database and a local archive."""

import logging
import os
import re
import sqlite3
from asyncio import sleep, to_thread, wait_for
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from datetime import time as wall_time
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from time import time
from typing import Protocol

from zakaz.drivematics_import import export_time, import_report
from zakaz.drivematics_roster import (
    archive_directory,
    expected_roster,
    prepare_export_receipts,
    record_export_receipt,
    report_receipts,
)
from zakaz.drivematics_xlsx import _MAX_FILE_BYTES, read_report_bytes
from zakaz.one_c_worker import OneCReadError
from zakaz.telematics_schedule import DIGEST_TIME, DRIVEMATICS_TIME, MOSCOW, moscow_slot

_LOG = logging.getLogger(__name__)
_FILENAME = re.compile(r"cars_[0-9]{13}\.xlsx")
_RETRY_SECONDS = 300
_BROWSER_TIMEOUT_SECONDS = 90
_BROWSER_BUSY = "1С уже выполняет проверку. Повторите после её завершения."
_LOGIN_REQUIRED = "Требуется ручной вход в кабинет в рабочем Chrome."
_CARS_TAB_REQUIRED = "Откройте одну вкладку «Машины» в рабочем Chrome."
_BROWSER_RETRY_NOTES = {
    "Завершите вход в Драйвматику в открытом браузере и повторите выгрузку.": _LOGIN_REQUIRED,
    "Войдите в кабинет Драйвматики в рабочем Chrome.": _LOGIN_REQUIRED,
    _BROWSER_BUSY: "Рабочий браузер занят.",
    "Откройте одну вкладку Драйвматики на странице «Машины».": _CARS_TAB_REQUIRED,
    "В рабочем Chrome открыто несколько вкладок «Машины». Для выгрузки нужна одна.": _CARS_TAB_REQUIRED,
    "Откройте страницу «Машины» Драйвматики в рабочем Chrome и войдите в кабинет.": (
        "Откройте вкладку «Машины» и проверьте вход в кабинет в рабочем Chrome."
    ),
}


class _ReportReader(Protocol):
    async def export_drivematics(self) -> tuple[str, bytes]: ...


class _ReportConflict(ValueError):
    pass


def _export_stamp(filename: str) -> datetime:
    if not _FILENAME.fullmatch(filename):
        raise ValueError("Имя выгрузки не соответствует формату Драйвматики")
    return export_time(filename, None)


def _same_export(destination: Path, content: bytes) -> None:
    if read_report_bytes(destination) != content:
        raise _ReportConflict


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        directory = os.open(path, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _stage_report(archive: Path, filename: str, content: bytes) -> Path:
    _export_stamp(filename)
    if len(content) > _MAX_FILE_BYTES:
        raise ValueError("Файл XLSX отчёта слишком большой.")
    archive.mkdir(exist_ok=True)
    inbox = archive / "pending"
    inbox.mkdir(exist_ok=True)
    pending = inbox / filename
    temporary = None
    try:
        with NamedTemporaryFile(dir=inbox, prefix=".download-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, pending)
        except FileExistsError:
            try:
                _same_export(pending, content)
            except _ReportConflict:
                _save_rejected(temporary, archive, filename)
                raise
        _sync_directory(inbox)
        _sync_directory(archive)
        _sync_directory(archive.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return pending


def _pending_reports(archive: Path) -> list[Path]:
    inbox = archive / "pending"
    if not inbox.exists():
        return []
    return sorted(
        path
        for path in inbox.iterdir()
        if _FILENAME.fullmatch(path.name) and not path.is_symlink() and path.is_file()
    )


def _archive_report(pending: Path, archive: Path) -> None:
    archived = archive / pending.name
    try:
        os.link(pending, archived)
    except FileExistsError:
        _same_export(archived, read_report_bytes(pending))
    _sync_directory(archive)
    pending.unlink(missing_ok=True)
    _sync_directory(pending.parent)


def _check_archive(pending: Path, archive: Path) -> None:
    archived = archive / pending.name
    if archived.exists():
        _same_export(archived, read_report_bytes(pending))


def _save_rejected(source: Path, archive: Path, filename: str) -> None:
    rejected = archive / "rejected"
    rejected.mkdir(exist_ok=True)
    folder = Path(mkdtemp(prefix="report-", dir=rejected))
    os.link(source, folder / filename)
    _sync_directory(folder)
    _sync_directory(rejected)
    _sync_directory(archive)


def _reject_pending(pending: Path, archive: Path) -> None:
    _save_rejected(pending, archive, pending.name)
    pending.unlink(missing_ok=True)
    _sync_directory(pending.parent)


async def _import_pending(pending: Path, archive: Path, database: Path) -> bool:
    try:
        await to_thread(_check_archive, pending, archive)
        exported = _export_stamp(pending.name)
        digest = await to_thread(lambda: sha256(read_report_bytes(pending)).hexdigest())
        await import_report(pending, database, exported)
        await to_thread(record_export_receipt, database, exported, digest, datetime.fromtimestamp(time(), UTC))
        await to_thread(_archive_report, pending, archive)
    except ValueError:
        await to_thread(_reject_pending, pending, archive)
        _LOG.warning("Драйвматика: повреждённый или конфликтный XLSX отложен для сверки.")
        return False
    return True


def _collection_complete(database: Path, start: datetime, now: datetime) -> bool:
    if not database.is_file():
        return False
    receipts = report_receipts(database, now, start=start)
    if not receipts:
        return False
    roster = expected_roster(database, start.date(), confirmed_before=now)
    expected = None if roster is None else roster.vins
    vintages: dict[int, set[str]] = defaultdict(set)
    bounds = tuple(stamp.astimezone(UTC).replace(tzinfo=None) for stamp in (start, now))
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        candidates = db.execute(
            """SELECT r.id, r.exported_at, r.content_sha256, v.vin
               FROM drivematics_reports r JOIN drivematics_readings v ON r.id = v.report_id
               WHERE r.exported_at >= ? AND r.exported_at <= ?""",
            tuple(stamp.isoformat(" ", timespec="microseconds") for stamp in bounds),
        )
        for report_id, export, digest, vin in candidates:
            exported = datetime.fromisoformat(export).replace(tzinfo=UTC)
            if (exported, digest) in receipts:
                vintages[report_id].add(vin)
    # With no independently approved roster, a valid import ends collection.
    # Its unknown completeness is shown in the digest.
    return any(expected is None or expected <= vins for vins in vintages.values())


def _claim_daily_export(
    archive: Path, database: Path, now: float, deadline: wall_time, *, start_date: date | None = None,
) -> float | None:
    """Reserve this attempt across runners. A crash retains only the short retry interval."""
    local_now = datetime.fromtimestamp(now, MOSCOW)
    if start_date is not None and local_now.date() < start_date:
        return datetime.combine(start_date, DRIVEMATICS_TIME, MOSCOW).timestamp()
    slot = moscow_slot(local_now, DRIVEMATICS_TIME)
    end = moscow_slot(local_now, deadline).timestamp()
    tomorrow = (slot + timedelta(days=1)).timestamp()
    if now < slot.timestamp():
        return slot.timestamp()
    if now >= end:
        return tomorrow
    archive.mkdir(exist_ok=True)
    with closing(sqlite3.connect(archive / "schedule.sqlite3")) as state, state:
        prepare_export_receipts(state)
        state.execute(
            "CREATE TABLE IF NOT EXISTS daily_export (id INTEGER PRIMARY KEY, attempted_at REAL NOT NULL)"
        )
        state.execute("BEGIN IMMEDIATE")
        row = state.execute("SELECT attempted_at FROM daily_export WHERE id = 1").fetchone()
        if _collection_complete(database, slot, local_now):
            return tomorrow
        if row and slot.timestamp() <= row[0] <= now and now - row[0] < _RETRY_SECONDS:
            retry = row[0] + _RETRY_SECONDS
            return retry if retry < end else tomorrow
        state.execute("INSERT OR REPLACE INTO daily_export VALUES (1, ?)", (now,))
    return None


async def drivematics_sync_loop(
    reader: _ReportReader,
    database: Path,
    *,
    start_date: date | None = None,
    deadline: wall_time = DIGEST_TIME,
) -> None:
    """Import the morning snapshot and retry missing coverage before the digest slot."""
    archive = archive_directory(database)
    _LOG.info(
        "Drivematics export scheduler active at %s–%s MSK; first date %s",
        DRIVEMATICS_TIME.strftime("%H:%M"), deadline.strftime("%H:%M"), start_date or "unrestricted",
    )
    while True:
        phase = "импорт сохранённого отчёта"
        retry_at = None
        try:
            for pending in await to_thread(_pending_reports, archive):
                await _import_pending(pending, archive, database)
            phase = "проверка срока следующей выгрузки"
            claimed_at = time()
            retry_at = await to_thread(
                _claim_daily_export, archive, database, claimed_at, deadline, start_date=start_date,
            )
            if retry_at is None:
                phase = "получение отчёта из браузера"
                local_now = datetime.fromtimestamp(claimed_at, MOSCOW)
                slot = moscow_slot(local_now, DRIVEMATICS_TIME)
                end = moscow_slot(local_now, deadline).timestamp()
                tomorrow = (slot + timedelta(days=1)).timestamp()
                retry_at = claimed_at + _RETRY_SECONDS
                retry_at = retry_at if retry_at < end else tomorrow
                if time() >= end:
                    await sleep(max(0.0, tomorrow - time()))
                    continue
                # A call begun within the window may finish late. Preserve its
                # file and receipt, while the digest still applies the cutoff.
                filename, content = await wait_for(reader.export_drivematics(), timeout=_BROWSER_TIMEOUT_SECONDS)
                phase = "сохранение XLSX"
                while True:
                    try:
                        pending = await to_thread(_stage_report, archive, filename, content)
                        break
                    except OSError:
                        _LOG.warning(
                            "Драйвматика: не удалось записать полученный XLSX. Повтор записи через пять минут."
                        )
                        await sleep(_RETRY_SECONDS)
                phase = "импорт нового отчёта"
                await _import_pending(pending, archive, database)
                if time() >= end or await to_thread(
                    _collection_complete, database, slot, datetime.fromtimestamp(time(), MOSCOW),
                ):
                    retry_at = tomorrow
        except _ReportConflict:
            _LOG.warning("Драйвматика: одноимённый XLSX отличается. Исходные файлы сохранены.")
        except Exception as error:
            note = (
                _BROWSER_RETRY_NOTES.get(str(error)) if isinstance(error, OneCReadError) else None
            )
            if note is None:
                _LOG.warning("Драйвматика: сбой на этапе «%s».", phase)
            else:
                _LOG.warning("Драйвматика: %s", note)
        await sleep(_RETRY_SECONDS if retry_at is None else max(0.0, retry_at - time()))
